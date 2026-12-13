"""Native loopback tests for Admin module-name saves and explicit reloads."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import tempfile
import time

from mmdvm_startup_smoke import Ini, port, request

ROOT = Path(__file__).resolve().parents[1]


def check_draft_edits(admin, ini, draft, active):
    def state():
        return admin('general_config_list')

    before = state()
    assert not before['draft_exists'] and before.get('draft_revision') == '', 'Missing empty-draft revision in list response'
    revision = before['revision']
    m17 = next(group['settings'] for group in before['groups'] if group['section'] == 'M17')
    running_port = next(field['value'] for field in m17 if field['key'] == 'Port')
    first_port, second_port, stale_port = [p for p in ('17001', '17002', '17003', '17004') if p != running_port][:3]
    changes = [{'section': 'M17', 'key': 'Port', 'value': first_port}]
    assert admin('general_config_edit', action='stage', revision=revision, changes=changes)['status'] == 'error'
    assert not draft.exists()
    first = admin('general_config_edit', action='stage', revision=revision, draft_revision='', changes=changes)
    assert first['status'] == 'ok', first.get('message')
    raw1 = draft.read_bytes()
    token1 = hashlib.sha256(raw1).hexdigest()
    assert first['draft_revision'] == token1
    snapshot = state()
    assert snapshot['draft_exists'] and snapshot['draft_revision'] == token1

    changes[0]['value'] = second_port
    refused = admin('general_config_edit', action='stage', revision=revision, draft_revision='', changes=changes)
    assert refused['status'] == 'error' and draft.read_bytes() == raw1
    second = admin('general_config_edit', action='stage', revision=revision, draft_revision=token1, changes=changes)
    assert second['status'] == 'ok', second.get('message')
    raw2 = draft.read_bytes()
    token2 = hashlib.sha256(raw2).hexdigest()
    assert token2 != token1 and second['draft_revision'] == state()['draft_revision'] == token2

    changes[0]['value'] = stale_port
    refused = admin('general_config_edit', action='stage', revision=revision, draft_revision=token1, changes=changes)
    assert refused['status'] == 'error' and draft.read_bytes() == raw2
    refused = admin('general_config_edit', action='discard', revision=revision, draft_revision=token1)
    assert refused['status'] == 'error' and draft.read_bytes() == raw2
    discarded = admin('general_config_edit', action='discard', revision=revision, draft_revision=token2)
    assert discarded['status'] == 'ok' and not draft.exists()
    after = state()
    assert not after['draft_exists'] and after['draft_revision'] == ''
    assert after['revision'] == revision and ini.read_bytes() == active
    print('[PASS] Draft stage and discard require the current byte revision; stale edits leave disk unchanged', flush=True)


def run(urfd):
    generate = runpy.run_path(str(ROOT / 'installer/configure.py'))['generate']
    with tempfile.TemporaryDirectory(prefix='urf-names-') as work:
        root = Path(work)
        files = generate('URF999', 'http://127.0.0.1/', modules='AB', data_dir=work)
        cfg = Ini(interpolation=None)
        cfg.read_string(files['urfd.ini'])
        admin_port, ws_port = port(socket.SOCK_STREAM), port(socket.SOCK_STREAM)
        while ws_port == admin_port:
            ws_port = port(socket.SOCK_STREAM)
        cfg['Admin']['Port'] = str(admin_port)
        cfg['WebSocket']['Port'] = str(ws_port)
        cfg['M17']['Port'] = str(port(socket.SOCK_DGRAM))
        for filename, contents in files.items():
            path = root / filename
            path.touch(mode=0o600)
            path.write_text(contents)
        ini = root / 'urfd.ini'
        with ini.open('w') as out:
            cfg.write(out)
        generated = ini.read_bytes()
        original = (generated.replace(b'DescriptionB = Module B\n', b'; B keeps the default\n')
                    .replace(b'DescriptionA = Module A\n', b'DescriptionA = Module A \t # A keeps this comment\n')
                    .replace(b'[Modules]\n', b'[Modules] # local labels\n')
                    .rstrip(b'\n').replace(b'\n', b'\r\n'))
        assert b'DescriptionB' not in original and b'; B keeps the default' in original
        ini.write_bytes(original)
        changes = [{'section': 'Modules', 'key': 'DescriptionA', 'value': 'Local Chat'}]
        log_path = root / 'reflector.log'
        with log_path.open('w+') as log:
            service = subprocess.Popen([urfd, ini], cwd=root, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        login = request(admin_port, cmd='auth', user='admin', **{'password': cfg['Admin']['Password']})
                        break
                    except ConnectionRefusedError:
                        if service.poll() is not None or time.monotonic() > deadline:
                            log.seek(0)
                            raise AssertionError('Loopback reflector failed to start: ' + log.read()[-2000:]) from None
                        time.sleep(0.08)
                assert login['status'] == 'ok'
                def admin(command, **fields):
                    return request(admin_port, cmd=command, token=login['token'], **fields)

                def hup_with(contents):
                    offset = log_path.stat().st_size
                    ini.write_bytes(contents)
                    service.send_signal(signal.SIGHUP)
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        output = log_path.read_bytes()[offset:]
                        if b'Reload complete, resuming...' in output:
                            assert b'GateKeeper: lists reloaded' in output, 'Explicit SIGHUP skipped the normal list reload'
                            assert b'Configuration reloaded successfully' in output
                            return
                        time.sleep(0.05)
                    raise AssertionError('Explicit SIGHUP did not complete')

                hup_with(original.replace(b'DescriptionA = Module A', b'DescriptionA = Reloaded Chat'))
                assert admin('general_config_list')['running_module_descriptions']['A'] == 'Reloaded Chat'
                hup_with(original)
                hup_with(original)
                print('[PASS] Explicit SIGHUP runs full reload with changed and unchanged INI', flush=True)

                before = admin('general_config_list')
                assert before['status'] == 'ok'
                revision = before['revision']
                draft = Path(str(ini) + '.general-draft.json')
                draft.touch(mode=0o600)
                draft.write_text(json.dumps({'revision': revision, 'changes': changes, 'restart_required': True}))
                loaded = admin('general_config_edit', action='load', revision=revision)
                assert loaded['status'] == 'ok' and loaded['changes'] == changes
                assert ini.read_bytes() == original
                offset = log_path.stat().st_size
                result = admin('general_config_edit', action='apply', revision=revision, changes=loaded['changes'])
                assert result['status'] == 'ok', f'Module descriptions must apply live: {result.get("message")}'
                expected = original.replace(b'DescriptionA = Module A', b'DescriptionA = Local Chat')
                assert expected != original and ini.read_bytes() == expected
                backup, = root.glob('urfd.ini.backup.*')
                assert backup.read_bytes() == original
                assert draft.exists(), 'A save must not silently delete an operator draft'
                after = admin('general_config_list')
                assert after['status'] == 'ok', 'Original Admin login must survive'
                assert after['running_module_descriptions']['A'] == 'Local Chat'
                assert b'SIGHUP received' not in log_path.read_bytes()[offset:]
                assert after['revision'] == result['revision']
                assert after['running_module_descriptions']['B'] == 'Module B'
                assert after['running_module_protocols'] == before['running_module_protocols']
                assert service.poll() is None and admin('status')['modules'] == 'AB'
                stale = admin('general_config_edit', action='apply', revision=revision, changes=changes)
                assert stale['status'] == 'error' and ini.read_bytes() == expected
                pending = expected.replace(b'DescriptionA = Local Chat', b'DescriptionA = Pending Chat')
                ini.write_bytes(pending)
                pending_revision = admin('general_config_list')['revision']
                refused = admin('general_config_edit', action='apply', revision=pending_revision, changes=changes)
                assert refused['status'] == 'error' and ini.read_bytes() == pending
                assert admin('general_config_list')['running_module_descriptions']['A'] == 'Local Chat'
                ini.write_bytes(expected)
                for edit in [{'section': 'Modules', 'key': 'Modules', 'value': 'ABC'},
                             {'section': 'Modules', 'key': 'DescriptionZ', 'value': 'Inactive'}]:
                    refused = admin('general_config_edit', action='apply', revision=after['revision'], changes=[edit])
                    assert refused['status'] == 'error' and ini.read_bytes() == expected
                print('[PASS] Old draft applies live; original session, module letters and permissions survive', flush=True)

                fields = next(group['settings'] for group in after['groups'] if group['section'] == 'Modules')
                assert {'key': 'DescriptionB', 'value': 'Module B', 'policy': 'live'} in fields, 'The inferred name is not editable'
                second = [{'section': 'Modules', 'key': 'DescriptionB', 'value': 'Local Events'}]
                for extra in [b'\r\n[Modules]\r\n', b'\r\n[Modules\r\n']:
                    ambiguous = expected + extra
                    ini.write_bytes(ambiguous)
                    current = admin('general_config_list')
                    refused = admin('general_config_edit', action='apply', revision=current['revision'], changes=second)
                    assert refused['status'] == 'error' and ini.read_bytes() == ambiguous
                ini.write_bytes(expected)
                changed = admin('general_config_edit', action='apply', revision=after['revision'], changes=second)
                assert changed['status'] == 'ok', changed.get('message')
                expected_b = expected.replace(b'[Modules] # local labels\r\n',
                                              b'[Modules] # local labels\r\nDescriptionB = Local Events\r\n')
                assert ini.read_bytes() == expected_b
                assert admin('general_config_list')['running_module_descriptions']['B'] == 'Local Events'

                duplicate = expected_b.replace(b'DescriptionB = Local Events\r\n',
                                               b'DescriptionB = Old Name\r\nDescriptionB = Local Events\r\n')
                ini.write_bytes(duplicate)
                current = admin('general_config_list')
                refused = admin('general_config_edit', action='apply', revision=current['revision'], changes=[
                    {'section': 'Modules', 'key': 'DescriptionB', 'value': 'Not written'}])
                assert refused['status'] == 'error' and ini.read_bytes() == duplicate
                ini.write_bytes(expected_b)
                print('[PASS] Inferred names are editable; insertion preserves CRLF and other bytes; ambiguous sections and duplicate keys refused', flush=True)
                # Clear only the obsolete legacy fixture before exercising API-created drafts.
                draft.unlink()
                check_draft_edits(admin, ini, draft, expected_b)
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
