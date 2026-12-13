"""Synthetic legacy Lighttpd install on a fresh GitHub-hosted VM; not a migration tool."""
import argparse
import base64
from configparser import ConfigParser
import hashlib
from contextlib import closing
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import sys
import tempfile
import time

# Python -I excludes the script directory. Load the sibling test helper only;
# the worker separately validates its own installed modules before using them.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_update_hosted as h
sys.path.pop(0)

OPT_IN = 'URF_APPROVED_UPDATE_HOSTED_LIGHTTPD'
PORT = 18443
ORIGIN = f'https://127.0.0.1:{PORT}'
WEB = Path('/var/www/html/urf')
CONFIG = Path('/etc/urf-approved-update-lighttpd-fixture')
LIGHTTPD = 'lighttpd.service'
REFLECTOR = 'urfd-ng.service'
SUPERVISOR = 'urf-config-supervisor.service'
UNITS = (REFLECTOR, LIGHTTPD, SUPERVISOR)
UNITDIR = Path('/etc/systemd/system')
MASK = UNITDIR / LIGHTTPD
DROP_IN = UNITDIR / (LIGHTTPD + '.d')
MANIFEST = h.STATE / 'install-manifest.json'
RECEIPT = h.STATE / 'approved-update-lighttpd-receipt.json'
LEGACY = b'\nURF999 unreceipted Lighttpd fixture\n'
NEXT = b'\nURF999 second signed Lighttpd fixture\n'
UNHEALTHY_LOG = 'URF999 synthetic candidate waiting without reflector listeners'
# Stay running until stopped, so rollback tests the startup health gate (90 s)
# without depending on whether systemd stop clears a failed unit's state.
UNHEALTHY_START = f'''#include <stdio.h>
#include <unistd.h>
int main(void) {{
    fputs("{UNHEALTHY_LOG}\\n", stderr);
    for (;;) pause();
}}
'''.encode('ascii')


def systemctl(*args, **kwargs):
    return h.command('/usr/bin/systemctl', *args, **kwargs)


def fresh(*, masked):
    paths = [h.TRUSTED, h.STATE, h.INI.parent, WEB, CONFIG, DROP_IN,
             WEB.parent / 'urf-fixture-other.txt', Path('/etc/urf-review-nginx.conf'),
             Path('/usr/local/share/urfd-ng'),
             Path('/usr/local/bin/urfd-ng'), Path('/usr/local/bin/urfd-inicheck'),
             Path('/usr/local/sbin/urf-config-supervisor')]
    # Alternate binaries/configs outside these destinations are never opened
    # or overwritten. Still refuse any conflicting loaded service or port.
    absent_units = (REFLECTOR, SUPERVISOR, 'urf-review-web.service', 'urfd.service', 'tcd.service',
                    'tcd-ng.service', 'mrefd.service', 'urf-approved-update.service', 'urf-approved-update.timer')
    if not masked:
        # The runner can have a residual package configuration directory even
        # with no daemon installed. The fixture never writes into that tree.
        paths += [MASK, Path('/usr/sbin/lighttpd')]
        absent_units += (LIGHTTPD,)
    conflicts = [str(path) for path in paths if os.path.lexists(path)]
    h.require(not conflicts, 'Existing install or fixture paths; refusing overwrite: ' + ', '.join(conflicts))
    for unit in absent_units:
        state = systemctl('show', '--property=LoadState', '--value', unit, check=False)
        h.require(state.stdout.strip() == b'not-found', f'Unexpected existing unit: {unit}')
    if masked:
        h.require(MASK.is_symlink() and os.readlink(MASK) == '/dev/null'
                  and systemctl('show', '--property=LoadState', '--value', LIGHTTPD,
                                check=False).stdout.strip() == b'masked'
                  and systemctl('show', '--property=ActiveState', '--value', LIGHTTPD,
                                check=False).stdout.strip() == b'inactive', 'Fixture package must be masked and inactive')
    for kind, port in ((socket.SOCK_STREAM, PORT), (socket.SOCK_STREAM, 10101),
                       (socket.SOCK_STREAM, 10102), (socket.SOCK_DGRAM, 17000)):
        with socket.socket(socket.AF_INET, kind) as listener:
            listener.bind(('127.0.0.1', port))


def prepare_packages():
    fresh(masked=False)
    # Stock packages may try to start the default public port-80 site. Mask it
    # before apt touches the host; unmask only after validating our loopback site.
    systemctl('mask', LIGHTTPD)
    fresh(masked=True)


def secure_parents():
    # Hosted images may grant the runner write access to these installation parents.
    for directory in map(Path, ('/usr/local', '/usr/local/bin', '/usr/local/sbin',
                                '/usr/local/etc', '/usr/local/lib')):
        mode = directory.lstat().st_mode
        h.require(stat.S_ISDIR(mode), 'Unexpected installation parent')
        os.chown(directory, 0, 0, follow_symlinks=False)
        directory.chmod(stat.S_IMODE(mode) & ~0o022)


def provision(tx, reflector, checker):
    w = tx.w
    files = w.generate('URF999', ORIGIN + '/urf/', modules='ABC')
    protected = []

    def put(path, data, mode, *, protect=True):
        w.write_new(path, data, mode)
        path.chmod(mode)
        if protect:
            protected.append(path)

    def public_dir(path):
        path.mkdir(mode=0o755)
        path.chmod(0o755)

    w.DATA.mkdir(mode=0o700)
    w.STATE.mkdir(mode=0o700)
    for name, data in files.items():
        put((w.STATE if name == 'health-policy.json' else w.DATA) / name, data, 0o600)
    put(w.BIN, reflector + LEGACY, 0o755, protect=False)
    put(w.CHECK, checker, 0o755)
    h.command(w.CHECK, '-q', h.INI)
    put(w.SUP, (h.ROOT / 'supervisor/urf-config-supervisor.py').read_bytes(), 0o755)
    put(w.STATE / 'activation-engine.py', (h.ROOT / 'supervisor/activation-engine.py').read_bytes(), 0o600)
    for directory in (WEB.parent.parent, WEB.parent, WEB):
        if not os.path.lexists(directory):
            public_dir(directory)
        tx.m.safe_parents(directory / 'check')
    assets = {name: (h.ROOT / 'source/dashboard' / name).read_bytes() for name in tx.DASHBOARD}
    for name, data in assets.items():
        path = WEB / name
        if not path.parent.exists():
            public_dir(path.parent)
        put(path, data + (b'\n// Unreceipted Lighttpd fixture.\n' if name == 'js/admin.js' else b''),
            0o644, protect=False)
    put(WEB / 'operator-local.txt', b'Unmanaged file inside the dashboard\n', 0o644)
    put(WEB.parent / 'urf-fixture-other.txt', b'Unrelated site content\n', 0o644)

    CONFIG.mkdir(mode=0o700)
    ca, cert, key = h.loopback_certificates(CONFIG)
    protected.extend((ca, cert, key))
    route = CONFIG / 'route.conf'
    put(route, '''$HTTP["url"] == "/ws" {
    proxy.server = ( "" => (( "host" => "127.0.0.1", "port" => 10102 )) )
    proxy.header = ( "upgrade" => "enable" )
}
''', 0o600)
    conf = CONFIG / 'lighttpd.conf'
    put(conf, f'''server.modules = ( "mod_openssl", "mod_indexfile", "mod_proxy" )
server.bind = "127.0.0.1"
server.port = {PORT}
server.username = "www-data"
server.groupname = "www-data"
server.document-root = "{WEB.parent}"
index-file.names = ( "index.html" )
ssl.engine = "enable"
ssl.pemfile = "{cert}"
ssl.privkey = "{key}"
include "{route}"
''', 0o600)
    public_dir(DROP_IN)
    put(DROP_IN / 'urf-fixture.conf', f'''[Service]
ExecStartPre=
ExecStartPre=/usr/sbin/lighttpd -tt -f {conf}
ExecStart=
ExecStart=/usr/sbin/lighttpd -D -f {conf}
IPAddressDeny=any
IPAddressAllow=127.0.0.1/32
''', 0o644)
    # Use the real normal monitor, but no restart policy for the test reflector.
    put(UNITDIR / REFLECTOR, f'''[Service]
Type=simple
ExecStart={w.BIN} {h.INI}
UMask=0077
IPAddressDeny=any
IPAddressAllow=127.0.0.1/32
''', 0o644)
    put(UNITDIR / SUPERVISOR, (h.ROOT / 'supervisor' / SUPERVISOR).read_bytes(), 0o644)
    h.command('/usr/sbin/lighttpd', '-tt', '-f', conf)
    systemctl('unmask', LIGHTTPD)
    systemctl('daemon-reload')
    for unit in UNITS:
        systemctl('start', unit)
    for unit in UNITS:
        fragment = systemctl('show', '--property=FragmentPath', '--value', unit).stdout.decode().strip()
        h.require(fragment.startswith('/'), 'No real installed unit fragment')
        protected.append(Path(fragment))
    return assets, protected, ca, cert


def services():
    keys = ('MainPID', 'InvocationID', 'ActiveState', 'SubState', 'UnitFileState')
    values = []
    for unit in UNITS:
        output = systemctl('show', '--property=' + ','.join(keys), unit).stdout.decode('ascii')
        state = dict(line.split('=', 1) for line in output.splitlines())
        h.require(state.keys() == set(keys) and int(state['MainPID']) > 1
                  and len(state['InvocationID']) == 32 and int(state['InvocationID'], 16)
                  and (state['ActiveState'], state['SubState']) == ('active', 'running'),
                  f'{unit} is not running')
        values.append(tuple(state[key] for key in keys))
    return tuple(values)


def monitor_ready(pid):
    try:
        sample = json.loads((h.STATE / 'health.json').read_bytes())
        return (sample['pid'] == int(pid) and sample['healthy'] is True
                and sample['mode'] == 'distribution-review-monitor' and sample['activation_enabled'] is False
                and 0 <= time.time() - sample['timestamp'] < 15 and 'error' not in sample)
    except (OSError, ValueError, KeyError):
        return False


def snapshot(path):
    st = path.lstat()
    h.require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1, 'Unsafe fixture file')
    return path.read_bytes(), st.st_ino, st.st_mtime_ns, st.st_mode, st.st_gid


def dashboard(assets, other, ca, cert):
    ctx = ssl.create_default_context(cafile=str(ca))
    expected_cert = ssl.PEM_cert_to_DER_cert(cert.read_text())

    def connect():
        client = HTTPSConnection('127.0.0.1', PORT, timeout=5, context=ctx)
        client.connect()
        h.require(client.sock.getpeercert(binary_form=True) == expected_cert, 'Wrong Lighttpd certificate')
        return client

    for path, data in ({('/urf/' if name == 'index.html' else '/urf/' + name): data
                        for name, data in assets.items()} | other).items():
        with closing(connect()) as client:
            client.request('GET', path)
            with client.getresponse() as rsp:
                h.require(rsp.status == 200 and rsp.read(len(data) + 1) == data, f'Wrong HTTPS content: {path}')
    # Lighttpd forwards the real upgrade to the reflector (no proxy mock).
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii'),
                                         usedforsecurity=False).digest()).decode('ascii')
    with closing(connect()) as client:
        client.request('GET', '/ws', headers={'Origin': ORIGIN, 'Connection': 'Upgrade', 'Upgrade': 'websocket',
                                             'Sec-WebSocket-Version': '13', 'Sec-WebSocket-Key': key})
        with client.getresponse() as rsp:
            h.require(rsp.status == 101 and rsp.getheader('Sec-WebSocket-Accept') == accept,
                      'Real reflector WebSocket upgrade failed through Lighttpd TLS')


def verify_backup(before, expected):
    all_backups = set(h.STATE.glob('approved-update-lighttpd-backup-*'))
    created = all_backups - before
    h.require(len(created) == 1 and before <= all_backups, 'Expected one new Lighttpd rollback snapshot')
    backup = created.pop()
    info = backup.lstat()
    h.require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700,
              'Lighttpd rollback snapshot is not private')
    actual = {p.name: h.private_snapshot(p)[0] for p in backup.iterdir()}
    h.require(actual == {name.replace('/', '!'): data for name, data in expected.items()},
              'Lighttpd backup did not contain exactly the previous managed files')
    return all_backups


def exercise(api, tx, legacy, scratch, reflector, checker, fixture):
    sources, protected_paths, ca, cert = fixture
    protected = {path: snapshot(path) for path in protected_paths}
    other = {path: protected[WEB.parent / path.lstrip('/')][0]
             for path in ('/urf/operator-local.txt', '/urf-fixture-other.txt')}
    initial = services()
    deadline = time.monotonic() + 90
    while not monitor_ready(initial[0][0]):
        h.require(time.monotonic() < deadline, 'Legacy fixture never reported healthy monitor-only state')
        time.sleep(1)
    binpath = tx.w.BIN
    old_assets = {name: (WEB / name).read_bytes() for name in sources}
    old_binary = binpath.read_bytes()
    h.require(old_binary == reflector + LEGACY and not os.path.lexists(RECEIPT),
              'Expected a distinct unreceipted reflector before bootstrap')

    def preserve():
        h.require(not os.path.lexists(MANIFEST), 'Lighttpd transaction created a wizard manifest')
        h.require(all(snapshot(path) == old for path, old in protected.items()),
                  'Lighttpd transaction changed protected configuration, TLS, units or unrelated files')

    def verify_running(prior, binary, admin):
        expected_assets = sources | {'js/admin.js': admin}
        h.require(binpath.read_bytes() == binary and all((WEB / name).read_bytes() == data
                  for name, data in expected_assets.items()), 'Lighttpd installed bytes do not match')
        current = services()
        h.require(current[1:] == prior[1:] and current[0][0] != prior[0][0] and current[0][1] != prior[0][1]
                  and current[0][2:] == prior[0][2:], 'Only the reflector should restart')
        h.require(monitor_ready(current[0][0]), 'Existing monitor has not verified the new reflector PID')
        preserve()
        dashboard(expected_assets, other, ca, cert)
        return current

    preserve()
    dashboard(old_assets, other, ca, cert)
    git = h.FixtureGit(scratch)
    files = {tx.DASHBOARD_PREFIX + name: h.ROOT / 'source/dashboard' / name for name in sources}
    anchor, first, admin = h.build_fixture(git, files, reflector, checker)
    pin = api.public_key(git.public)
    native = h.fixture_native(api, legacy)
    with h.https_fixture(api, scratch, git, anchor, opt_in=OPT_IN) as (source, observe):
        worker = api.Worker(api.State(), source, api.Native(tx), lighttpd=native)

        def enrolled(result, target):
            revision, approval = target
            h.require((result['phase'], result['installed'], result['candidate'], result['approval'])
                      == ('updated', revision, revision, approval), 'Exact signed Lighttpd update did not install: '
                      + (worker.diagnostic or 'unexpected status'))
            receipt = h.sha(h.private_snapshot(RECEIPT)[0])
            h.require(worker.policy() == {'format': 1, 'installed': revision, 'receipt': receipt,
                      'signing_key': pin, 'mode': 'manual', 'layout': api.LIGHTTPD}
                      and native.receipt_for_revision(revision) == receipt, 'Wrong enrolled Lighttpd receipt')
            h.require(worker.attempt() is None and worker.state.read('bootstrap.json')[1] is None
                      and worker.state.read('request.json')[1] is None, 'Successful update left pending state')
            return receipt

        with observe('Lighttpd bootstrap preview'):
            offer = worker.bootstrap_lighttpd(anchor, pin)
        h.require(offer == {'candidate': first[0], 'approval': first[1]} and worker.policy() is None
                  and not os.path.lexists(RECEIPT) and binpath.read_bytes() == old_binary and services() == initial
                  and all((WEB / name).read_bytes() == data for name, data in old_assets.items()),
                  'Bootstrap preview changed the legacy installation or returned the wrong signed IDs')
        preserve()
        with observe('Lighttpd confirmed bootstrap'):
            first_receipt = enrolled(worker.bootstrap_lighttpd(anchor, pin, *first), first)
        first_services = verify_running(initial, reflector + h.APPROVED, admin)
        first_backups = verify_backup(set(), old_assets | {'urfd-ng': old_binary})
        print('[PASS] First signed Git HTTPS install replaced unreceipted software; only reflector restarted; '
              'dashboard HTTPS and /ws preserved', flush=True)

        # Queue through the existing authenticated Admin TCP integration, not a fabricated request file.
        cfg = ConfigParser(interpolation=None)
        cfg.read_string(h.INI.read_text())
        admin += b'// Second signed Lighttpd asset.\n'
        git.put(tx.DASHBOARD_PREFIX + 'js/admin.js', admin)
        git.put(tx.REFLECTOR_PREFIX + 'artifact-marker', NEXT)
        second = git.commit('Second signed synthetic Lighttpd update', 2)
        with observe('Lighttpd Admin offer'):
            h.queue(worker, cfg, second, first[0])
        h.require(services() == first_services and native.receipt() == first_receipt, 'Queuing applied the update early')
        with observe('Lighttpd approved update'):
            second_receipt = enrolled(worker.poll(apply=True), second)
        h.require(second_receipt != first_receipt, 'Next approval did not advance the receipt')
        second_services = verify_running(first_services, reflector + NEXT, admin)
        print('[PASS] Next Admin-approved signed Git HTTPS update advanced the exact Lighttpd receipt', flush=True)

        failed = h.broken_fixture(git, admin, number=3, startup_source=UNHEALTHY_START)
        with observe('Lighttpd rollback candidate offer'):
            h.queue(worker, cfg, failed, second[0])
        h.require(services() == second_services and native.receipt() == second_receipt, 'Failure queue changed live software')
        policy = h.private_snapshot(h.CHANNEL / 'policy.json')
        raw = h.private_snapshot(RECEIPT)[0]
        backups = set(h.STATE.glob('approved-update-lighttpd-backup-*'))
        h.require(len(backups) == 2 and first_backups <= backups, 'Expected retained first and second rollback snapshots')
        since = int(time.time())
        with observe('Lighttpd rollback candidate apply'):
            result = worker.poll(apply=True)
        expected = {'format': 1, 'installed': second[0], 'candidate': failed[0], 'approval': failed[1], 'phase': 'failed'}
        attempt = worker.attempt()
        if attempt is None:
            raise h.CheckFailed('Unhealthy candidate did not retain a maintenance journal')
        h.require(all(result[k] == v and attempt[k] == v for k, v in expected.items())
                  and attempt['prior_receipt'] == second_receipt and attempt['checkpoint'] is not None,
                  'Unhealthy candidate did not retain the exact failed attempt: ' + (worker.diagnostic or 'unexpected status'))
        log = h.command('/usr/bin/journalctl', '--quiet', '--no-pager', '--unit=' + REFLECTOR,
                        f'--since=@{since}', '--grep=' + UNHEALTHY_LOG)
        h.require(UNHEALTHY_LOG.encode() in log.stdout, 'Failed candidate never ran under the actual reflector service')
        recovered = verify_running(second_services, reflector + NEXT, admin)
        h.require(h.private_snapshot(RECEIPT)[0] == raw and native.receipt_for_revision(second[0]) == second_receipt
                  and h.private_snapshot(h.CHANNEL / 'policy.json') == policy, 'Rollback changed the receipt or enrollment')
        new_backups = verify_backup(backups, sources | {'js/admin.js': admin, 'urfd-ng': reflector + NEXT, 'receipt.json': raw})
        h.require({path.name for path in new_backups - backups} == {attempt['checkpoint']['backup']},
                  'Journal does not name the exact Lighttpd rollback backup')
        journal = h.private_snapshot(h.CHANNEL / 'attempt.json')
        with observe('Lighttpd failed journal blocks retry', download=False):
            again = worker.poll(apply=True)
        h.require(all(again[k] == v for k, v in expected.items()) and h.private_snapshot(h.CHANNEL / 'attempt.json') == journal
                  and worker.state.read('request.json')[1] is None and services() == recovered
                  and set(h.STATE.glob('approved-update-lighttpd-backup-*')) == new_backups,
                  'Failed signed update was retried or lost its inspection evidence')
        with observe('Lighttpd reconcile verified rollback', download=False):
            worker.reconcile(second[0])
        h.require(worker.attempt() is None and h.private_snapshot(h.CHANNEL / 'policy.json')[0] == policy[0]
                  and worker.state.read(f'retired-{failed[0]}.json')[0] == attempt and services() == recovered,
                  'Lighttpd reconciliation did not verify and retire the failed candidate without a restart')
        print('[PASS] Real failed health gate restored software and receipt; no retry or web/monitor restart', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('prepare-packages', 'accept'))
    args = parser.parse_args()
    h.require_hosted(OPT_IN)
    h.require(os.getegid() == 0, 'Root group required')
    os.umask(0o077)
    if args.mode == 'prepare-packages':
        prepare_packages()
        return
    fresh(masked=True)
    reflector = (h.ROOT / 'source/reflector/urfd').read_bytes()
    checker = (h.ROOT / 'source/reflector/inicheck').read_bytes()
    secure_parents()
    api, tx = h.bootstrap()
    legacy = api.trusted_transaction(api.LIGHTTPD)
    fixture = provision(tx, reflector, checker)
    with tempfile.TemporaryDirectory(prefix='.approved-update-lighttpd-fixture-', dir=h.STATE) as scratch:
        exercise(api, tx, legacy, Path(scratch), reflector, checker, fixture)


if __name__ == '__main__':
    try:
        main()
    except h.CheckFailed as exc:
        sys.exit(f'Hosted Lighttpd signed update acceptance: {exc}')
    except Exception as exc:
        sys.exit(f'Hosted Lighttpd signed update acceptance stopped: {type(exc).__name__} (private details omitted)')
