"""Test persisted outbound client settings through a disposable loopback Admin socket.

Run as root inside a disposable namespace or hosted test runner, using a freshly
built reflector and its matching checker at /usr/local/bin/urfd-inicheck.
The fixture never connects to a DMR master; even configured masters are loopback.
"""
import argparse
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import time

from mmdvm_startup_smoke import Ini, port, request

ROOT = Path(__file__).resolve().parents[1]


def run(executable):
    assert os.geteuid() == 0, 'Run in a disposable user namespace or hosted runner'
    checker = Path('/usr/local/bin/urfd-inicheck')
    assert checker.is_file(), 'The matching checker must be installed in the test namespace'
    generate = runpy.run_path(str(ROOT / 'installer/configure.py'))['generate']
    with tempfile.TemporaryDirectory(prefix='mmdvm-editor-') as work:
        root = Path(work)
        files = generate('URF999', 'http://127.0.0.1/', modules='AB', data_dir=work)
        config = Ini(interpolation=None)
        config.read_string(files['urfd.ini'])
        admin_port, ws_port = port(socket.SOCK_STREAM), port(socket.SOCK_STREAM)
        while ws_port == admin_port:
            ws_port = port(socket.SOCK_STREAM)
        config['Admin']['Port'] = str(admin_port)
        config['WebSocket']['Port'] = str(ws_port)
        config['M17']['Port'] = str(port(socket.SOCK_DGRAM))
        config['Modules']['ProtocolsA'] = 'M17,MMDVMClient'
        config['Modules']['ProtocolsB'] = 'M17,MMDVMClient'
        config['MMDVMClient.Fixture'] = {'Instance': '2', 'Enable': 'false',
            'DmrId': '123456702', 'Network': 'amcomm.network', 'TG3155': 'B,TS2'}
        for filename, data in files.items():
            path = root / filename
            path.touch(mode=0o600)
            path.write_text(data)
        ini = root / 'urfd.ini'
        with ini.open('w') as out:
            config.write(out)
        subprocess.run([checker, '-q', ini], check=True, capture_output=True, timeout=5)
        with subprocess.Popen([executable, ini], cwd=root, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as service:
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        login = request(admin_port, cmd='auth', user='admin', **{
                            'password': config['Admin']['Password']})
                        break
                    except ConnectionRefusedError:
                        if service.poll() is not None or time.monotonic() > deadline:
                            raise AssertionError('Fixture Admin socket failed to start') from None
                        time.sleep(0.05)
                assert login['status'] == 'ok'

                def admin(command, **kwargs):
                    return request(admin_port, token=login['token'], cmd=command, **kwargs)

                def inspect():
                    result = admin('bm_list')
                    assert result['status'] == 'ok'
                    return result, next(row for row in result['clients'] if row['name'] == 'MMDVMClient')

                before, placeholder = inspect()
                assert 'missing_settings' in placeholder, 'Placeholder reports no setup requirements'
                assert {'MasterAddress', 'MasterPort', 'Callsign', 'Password'} <= set(placeholder['missing_settings'])
                assert placeholder['password_set'] is False and placeholder['api_key_set'] is False

                fields = dict(name='MMDVMClient', dmrid='1234567', tg='123', module='A', ts=2,
                              enabled=True, create=False, network='brandmeister.network')
                original = ini.read_bytes()
                amcomm_secret = 'SyntheticAmCommFixture'
                amcomm = dict(name='MMDVMClient.AmComm', dmrid='123456704', tg='456', module='B', ts=2,
                              enabled=False, create=True, network='amcomm.network', revision=before['revision'],
                              bridge_password=amcomm_secret)
                refused = admin('bm_save', callsign='', **amcomm)
                assert refused['status'] == 'error' and 'Invalid Callsign' in refused['message']
                assert ini.read_bytes() == original
                added = admin('bm_save', callsign='N0BBB', **amcomm)
                assert added['status'] == 'ok', added.get('message')
                reread, primary = inspect()
                row = next(c for c in reread['clients'] if c['name'] == amcomm['name'])
                assert not primary['enabled'] and 'Callsign' in primary['missing_settings']
                assert row['settings']['Callsign'] == 'N0BBB' and row['password_set']
                assert row['network'] == 'amcomm.network' and not row['missing_settings']
                assert amcomm_secret not in json.dumps((added, reread))
                subprocess.run([checker, '-q', ini], check=True, capture_output=True, timeout=5)
                print('[PASS] fresh installer INI: authenticated AmComm add and readback without a configured primary')
                # Reset only the disposable fixture for the independent primary-edit cases below.
                ini.write_bytes(original)
                before, _ = inspect()
                missing = admin('bm_save', revision=before['revision'], settings={}, **fields)
                assert missing['status'] == 'error' and 'MasterAddress' in missing['message']
                assert ini.read_bytes() == original
                legacy_named = original.split(b'[MMDVMClient.Fixture]', 1)[1]

                pw_marker = 'SyntheticRadioFixture'
                api_marker = 'SyntheticApiFixture'
                settings = {'Network': 'brandmeister.network', 'MasterAddress': '127.0.0.1',
                            'MasterPort': str(port(socket.SOCK_DGRAM)), 'Callsign': 'N0AAA',
                            'Location': 'Fixture city', 'Description': 'Loopback test',
                            'URL': 'https://example.invalid/', 'RxFreq': '430000000',
                            'TxFreq': '439000000', 'Latitude': '42.5', 'Longitude': '-88.25',
                            'BlockProtocols': 'YSF,M17', 'Password': pw_marker,
                            'BrandMeisterApiKey': api_marker}
                saved = admin('bm_save', revision=before['revision'], settings=settings, **fields)
                assert saved['status'] == 'ok', saved.get('message')
                assert pw_marker not in json.dumps(saved) and api_marker not in json.dumps(saved)
                after, row = inspect()
                assert after['restart_required'], 'Primary connection activation needs explicit restart'
                assert row['enabled'] and row['password_set'] and row['api_key_set']
                assert not row['missing_settings']
                assert {k: row['settings'][k] for k in ('MasterAddress', 'URL', 'Description')} == {
                    k: settings[k] for k in ('MasterAddress', 'URL', 'Description')}
                assert pw_marker not in json.dumps(after) and api_marker not in json.dumps(after)
                assert b'[MMDVMClient.Fixture]' + legacy_named in ini.read_bytes()
                assert (ini.stat().st_mode & 0o777) == 0o600

                snapshot = ini.read_bytes()
                stale = admin('bm_save', revision=before['revision'], settings={'Location': 'Stale'}, **fields)
                assert stale['status'] == 'error' and ini.read_bytes() == snapshot
                bad = admin('bm_save', revision=after['revision'], settings={'MasterPort': '12'}, **fields)
                assert bad['status'] == 'error' and ini.read_bytes() == snapshot
                oversized = admin('bm_save', revision=after['revision'], settings={'RxFreq': '1000000000'}, **fields)
                assert oversized['status'] == 'error' and ini.read_bytes() == snapshot, 'Frequency must fit the registration field'
                mislabeled = admin('bm_save', revision=after['revision'], settings={
                    'MasterAddress': 'fixture.master.brandmeister.network', 'Network': 'amcomm.network',
                    'Password': 'SyntheticReplacement'}, **fields)
                assert mislabeled['status'] == 'error' and ini.read_bytes() == snapshot
                unlabeled = admin('bm_save', revision=after['revision'], settings={
                    'MasterAddress': 'fixture.amcomm.network', 'Network': '',
                    'Password': 'SyntheticReplacement'}, name='MMDVMClient.Fixture', dmrid='123456702',
                    tg='3155', module='B', ts=2, enabled=True, create=False, network='amcomm.network')
                assert unlabeled['status'] == 'error' and ini.read_bytes() == snapshot, 'Known AmComm masters require the correct Network label'
                inherited = admin('bm_save', revision=after['revision'], settings={
                    'MasterAddress': 'localhost', 'Password': 'SyntheticReplacement'}, **fields)
                assert inherited['status'] == 'error' and ini.read_bytes() == snapshot, 'Primary edit redirected an inheriting client'
                own_destination = admin('bm_save', revision=after['revision'], settings={
                    'MasterAddress': 'localhost'}, name='MMDVMClient.Fixture', dmrid='123456702',
                    tg='3155', module='B', ts=2, enabled=False, create=False, network='amcomm.network')
                assert own_destination['status'] == 'error' and ini.read_bytes() == snapshot, 'Destination changed with an inherited password'
                changed = admin('bm_save', revision=after['revision'], settings={
                    'Description': 'Updated example module label', 'Location': '',
                    'Password': '', 'BrandMeisterApiKey': ''}, **fields)
                assert changed['status'] == 'ok', changed.get('message')
                _, row = inspect()
                assert row['settings']['Description'] == 'Updated example module label'
                assert not row['settings'].get('Location')
                assert row['password_set'] and row['api_key_set']
                saved_config = Ini(interpolation=None)
                saved_config.read(ini)
                assert saved_config['MMDVMClient']['Password'] == pw_marker
                assert saved_config['MMDVMClient']['BrandMeisterApiKey'] == api_marker
                assert b'[MMDVMClient.Fixture]' + legacy_named in ini.read_bytes()
                # Legacy named client pins its destination but inherits the primary's credential.
                with ini.open('a') as out:
                    out.write('MasterAddress = localhost\nMasterPort = 62031\n')
                legacy, _ = inspect()
                legacy_bytes = ini.read_bytes()
                wrong_destination = admin('bm_save', revision=legacy['revision'], settings={
                    'Password': 'SyntheticReplacement'}, **fields)
                assert wrong_destination['status'] == 'error' and ini.read_bytes() == legacy_bytes, 'Primary credential would be reused at a different destination'
                custom_secret = 'SyntheticIndependentMaster'
                custom = dict(name='MMDVMClient.Custom', dmrid='123456703', tg='123', ts=2,
                              enabled=True, create=True, network='custom', custom_network='fixture-dmr',
                              master_address='127.0.0.1', master_port=str(port(socket.SOCK_DGRAM)),
                              callsign='N0BBB', bridge_password=custom_secret, revision=legacy['revision'])
                unauthenticated = request(admin_port, cmd='bm_save', module='B', **custom)
                assert unauthenticated['status'] == 'error' and ini.read_bytes() == legacy_bytes
                overlap = admin('bm_save', module='A', **custom)
                assert overlap['status'] == 'error' and 'Custom network module conflict' in overlap['message'], overlap
                for key, value in [('custom_network', ''), ('custom_network', 'AmComm.Network'),
                                   ('master_address', 'https://127.0.0.1'), ('master_port', '12'),
                                   ('callsign', ''), ('bridge_password', ''),
                                   ('bridge_password', custom_secret + '\nEnable=false')]:
                    refused = admin('bm_save', module='B', **dict(custom, **{key: value}))
                    assert refused['status'] == 'error' and custom_secret not in json.dumps(refused)
                    assert ini.read_bytes() == legacy_bytes
                saved_custom = admin('bm_save', module='B', **custom)
                assert saved_custom['status'] == 'ok', saved_custom.get('message')
                updated, _ = inspect()
                row = next(c for c in updated['clients'] if c['name'] == custom['name'])
                assert row['network'] == 'fixture-dmr' and row['password_set'] and not row['missing_settings']
                for reply in (saved_custom, updated):
                    assert custom_secret not in json.dumps(reply) and pw_marker not in json.dumps(reply)
                saved_config.read(ini)
                section = saved_config[custom['name']]
                assert section['Password'] == custom_secret and section['MasterPort'] == custom['master_port']
                assert section['MasterAddress'] == '127.0.0.1' and section['Callsign'] == 'N0BBB'
                assert section['BlockProtocols'] == 'MMDVMClient' and section['TG123'] == 'B,TS2'
                assert saved_config['MMDVMClient']['Password'] == pw_marker
                print('[PASS] loopback Admin: setup, private persistence, redaction, stale/invalid saves, unchanged sibling')
                print('[PASS] custom DMR client: authenticated save, overlap rejection, explicit endpoint and redacted password')
            finally:
                service.terminate()
                try:
                    service.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    service.kill()
                    service.wait()
                    raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('urfd', type=Path)
    run(parser.parse_args().urfd.resolve(strict=True))
