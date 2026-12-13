"""Synthetic legacy Lighttpd acceptance on fresh GitHub-hosted VMs only."""
import argparse
import base64
from configparser import ConfigParser
import hashlib
from contextlib import closing, contextmanager
from http.client import HTTPSConnection
from importlib import import_module
import json
import os
from pathlib import Path
import re
import runpy
import socket
import ssl
import stat
import sys
import tarfile
import tempfile
import time
from unittest.mock import patch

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
TIMER = 'urf-approved-update.timer'
UPDATE_SERVICE = 'urf-approved-update.service'
UNITS = (REFLECTOR, LIGHTTPD, SUPERVISOR)
UNITDIR = Path('/etc/systemd/system')
MASK = UNITDIR / LIGHTTPD
DROP_IN = UNITDIR / (LIGHTTPD + '.d')
MANIFEST = h.STATE / 'install-manifest.json'
RECEIPT = h.STATE / 'approved-update-lighttpd-receipt.json'
LEGACY = b'\nURF999 unreceipted Lighttpd fixture\n'
NEXT = b'\nURF999 second signed Lighttpd fixture\n'
MARKER = Path(str(h.INI) + '.activation-enabled')
ARMED_POLICY = b'''{
  "required_transcoder_sessions": 0,
  "required_bridge_names": [],
  "fixture_metadata": {"activation_allowed": true},
  "activation_allowed": true
}
'''
MONITOR_POLICY = ARMED_POLICY.replace(b'  "activation_allowed": true\n', b'  "activation_allowed": false\n')
FIXTURE_ASSETS = ('css/dashboard.css', 'favicon.svg', 'fonts/SAIRA-OFL.txt', 'index.html',
                  'js/admin.js', 'js/countries.js', 'js/dashboard.js')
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
                    'tcd-ng.service', 'mrefd.service', UPDATE_SERVICE, TIMER)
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


def provision(tx, reflector, checker, *, migration=None):
    w = tx.w
    files = w.generate('URF999', ORIGIN + '/urf/', modules='ABC')
    predecessor = h.ROOT / 'supervisor'
    supervisor, engine, unit = ((predecessor / name).read_bytes() for name in
                                ('urf-config-supervisor.py', 'activation-engine.py', SUPERVISOR))
    if migration is not None:
        h.require(tuple(map(h.sha, (supervisor, engine, unit))) ==
                  (migration.SCRIPT_SHA, migration.ENGINE_SHA, migration.UNIT_SHA),
                  'Fixture is not the exact reviewed supervisor, engine and unit predecessor')
        files['health-policy.json'] = ARMED_POLICY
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
        policy = name == 'health-policy.json'
        put((w.STATE if policy else w.DATA) / name, data, 0o600, protect=not policy or migration is None)
    if migration is not None:
        put(MARKER, b'production-v1\n', 0o600, protect=False)
    put(w.BIN, reflector + LEGACY, 0o755, protect=False)
    put(w.CHECK, checker, 0o755)
    h.command(w.CHECK, '-q', h.INI)
    put(w.SUP, supervisor, 0o755)
    put(w.STATE / 'activation-engine.py', engine, 0o600)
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
    # Use the pinned supervisor, but no restart policy for the test reflector.
    put(UNITDIR / REFLECTOR, f'''[Service]
Type=simple
ExecStart={w.BIN} {h.INI}
UMask=0077
IPAddressDeny=any
IPAddressAllow=127.0.0.1/32
''', 0o644)
    put(UNITDIR / SUPERVISOR, unit, 0o644)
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


def monitor_ready(pid, *, armed=False, since=0.0):
    try:
        sample = json.loads((h.STATE / 'health.json').read_bytes())
        mode = 'distribution-activation' if armed else 'distribution-review-monitor'
        return (sample['pid'] == int(pid) and sample['healthy'] is True
                and sample['mode'] == mode and sample['activation_enabled'] is armed and sample['timestamp'] >= since
                and 0 <= time.time() - sample['timestamp'] < 15 and 'error' not in sample)
    except (OSError, ValueError, KeyError, TypeError):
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


def fixture_worker(url, anchor, command, *args):
    # Invoke the real installed worker CLI in a separate isolated interpreter.
    # Only its source constructor and ancestry anchor are injected, never its
    # configuration, state, signer verification or transaction implementation.
    h.require(re.fullmatch(r'https://127\.0\.0\.1:[0-9]{1,5}/fixture\.git', url)
              and command in ('offer-lighttpd', 'bootstrap-lighttpd'),
              'Hosted worker supports only fixture HTTPS offer and bootstrap')
    code = '''
import runpy, sys
path, url, anchor, *arguments = sys.argv[1:]
main = runpy.run_path(path)['main']
defaults = main.__globals__
source = defaults['GitSource']
defaults.update(GitSource=lambda: source(url), BOOTSTRAP_ANCHOR=anchor)
raise SystemExit(main(arguments))
'''
    result = h.command('/usr/bin/python3', '-I', '-B', '-c', code, h.TRUSTED / 'approved_updates.py',
                       url, anchor, command, *args, timeout=600, check=False)
    h.require(result.returncode == 0, f'Installed worker refused fixture {command} ({result.returncode})')
    return json.loads(result.stdout)


@contextmanager
def prevent_timer_transfer(state):
    # The production launcher already holds worker and request locks during
    # timer activation. Also move the synthetic policy aside so a due timer
    # cannot race cleanup. Leave it held if cleanup cannot disarm the timer.
    policy = state.path / 'policy.json'
    held = state.path / '.hosted-timer-policy-held'
    h.require(state.open(), 'Missing channel state before timer bookkeeping')
    record, stamp = state.read('policy.json')
    h.require(stamp is not None and record['mode'] == 'manual' and not os.path.lexists(held),
              'Expected verified manual enrollment before timer bookkeeping')
    policy.rename(held)
    try:
        yield
    finally:
        systemctl('stop', TIMER)
        systemctl('stop', UPDATE_SERVICE)
        for unit in (TIMER, UPDATE_SERVICE):
            inactive = systemctl('show', '--property=ActiveState', '--value', unit)
            h.require(inactive.stdout.strip() == b'inactive', 'Update timer or service did not quiesce')
        systemctl('disable', '--no-reload', TIMER)
        disabled = systemctl('is-enabled', TIMER, check=False)
        h.require(disabled.returncode == 1 and disabled.stdout.strip() == b'disabled', 'Update timer did not disarm')
        h.require(not os.path.lexists(policy), 'Update policy was unexpectedly recreated')
        held.rename(policy)


class UpgradeStageFailed(Exception):
    """A fixed test diagnostic outside the launcher's RuntimeError handlers."""


def migration_refusal(exc):
    # Both the migrator and launcher suppress exception context for operators.
    # On this synthetic host, recover the first refusal without printing it.
    reasons = {
        'Cannot establish supervisor is stopped': 'stop verification',
        'Unexpected pending job for legacy installation': 'pending unit job',
        'Supervisor lifecycle contract, reflector or Lighttpd invocation changed': 'loaded lifecycle drift',
        'Native files or activation state changed during monitor migration': 'protected state drift',
        'Unexpected supervisor invocation during migration': 'supervisor invocation drift',
        'Fresh healthy monitor report was not verified': 'fresh monitor health',
        'Unsafe file in managed native transaction': 'unsafe transaction file',
        'Native transaction file changed while reading': 'transaction file read race',
        'Native configuration transaction is busy': 'transaction lock busy',
        'Supervisor migration plan changed; no service action taken': 'plan drift before service action',
        'Supervisor migration plan changed before the first service operation': 'plan drift after checkpoint',
    }
    phases = {
        '_snapshot': 'pre-write snapshot', '_lock': 'transaction lock', '_backup': 'migration checkpoint',
        '_quiet': 'stop verification', '_before_write': 'pre-write verification',
        '_install_monitor_policy': 'monitor policy write', '_start_and_verify': 'restart or health verification',
        '_restore': 'rollback verification', '_transition': 'monitor transition', '_finish': 'migration completion',
    }
    reason, outcome = 'unknown cause', None
    for _ in range(12):
        message = str(exc)
        if message.startswith('Supervisor migration failed; prior state restored;'):
            outcome = 'prior state restored'
        elif message.startswith('Supervisor migration not verified; inspect private recovery evidence'):
            outcome = 'recovery not verified'
        else:
            phase = None
            tb = exc.__traceback__
            while tb is not None:
                code = tb.tb_frame.f_code
                if code.co_filename.endswith('/legacy_supervisor_upgrade.py'):
                    phase = phases.get(code.co_name, phase)
                tb = tb.tb_next
            if phase == 'transaction lock' and isinstance(exc, BlockingIOError):
                phase = 'transaction lock busy'
            # Following the context inward prefers the original transition
            # error over the error raised while attempting to restore it.
            reason = reasons.get(message) or phase or 'unknown cause'
        exc = exc.__cause__ or exc.__context__
        if exc is None:
            break
    return f'{reason} / {outcome}' if outcome else reason


@contextmanager
def upgrade_stage(stage, refusal):
    """Name the failing synthetic acceptance phase without echoing payloads."""
    categories = (
        ('interpreter environment', 'supervisor interpreter'),
        ('bytecode', 'supervisor bytecode'),
        ('WebSocket', 'websocket'),
        ('certificate', 'https certificate'),
        ('dashboard bytes', 'static dashboard'),
        ('loaded systemd', 'loaded service contract'),
        ('timer unit or worker service', 'loaded updater contract'),
        ('existing update timer or service', 'existing updater state'),
        ('prerequisite', 'missing prerequisite'),
        ('Unsafe directory', 'installation directory'),
        ('healthy', 'supervisor health'),
        ('publisher', 'publisher pin'),
        ('private root-owned directory', 'bundle ownership'),
        ('private recovery', 'migration recovery'),
        ('No software was installed', 'unexpected approval'),
        ('exact manual-mode enrollment', 'manual enrollment'),
        ('Lighttpd', 'lighttpd routing or layout'),
    )
    try:
        yield
    except refusal as exc:
        if stage == 'supervisor migration':
            category = migration_refusal(exc)
        else:
            message = str(exc).casefold()
            category = next((label for text, label in categories if text.casefold() in message),
                            'unclassified refusal')
        raise UpgradeStageFailed(f'{stage} / {category}') from None


def bundle_for(git, scratch, first):
    revision, approval = first
    fingerprint = h.command('/usr/bin/ssh-keygen', '-l', '-E', 'sha256', '-f', git.public).stdout.decode().split()[1]
    archive = scratch / 'upgrade.tar.gz'
    h.command('/usr/bin/python3', '-I', '-B', h.ROOT / 'scripts/build-upgrade-bundle.py',
              '--source', h.ROOT, '--publisher-key', git.public, '--fingerprint', fingerprint,
              '--candidate', revision, '--approval', approval, '--output', archive)
    with tarfile.open(archive, 'r:gz') as bundle:
        bundle.extractall(scratch, filter='data')
    root = scratch / 'urfd-ng-upgrade'
    entry = runpy.run_path(str(root / 'upgrade-existing.py'))
    with upgrade_stage('bundle extraction and descriptor', entry['UpgradeError']):
        entry['trust_bundle'](root)
        release = entry['parse_release'](entry['read_release_file'](root / 'upgrade-release.json', 4096))
    h.require((release.candidate, release.approval, release.fingerprint) == (revision, approval, fingerprint),
              'Archived release descriptor did not match the fixture')
    return root, entry, release


def exercise_upgrade(scratch, reflector, checker):
    git = h.FixtureGit(scratch)
    files = {'source/dashboard/' + name: h.ROOT / 'source/dashboard' / name for name in FIXTURE_ASSETS}
    anchor, first, admin = h.build_fixture(git, files, reflector, checker)
    root, entry, release = bundle_for(git, scratch, first)
    legacy = import_module('approved_update_lighttpd')
    migration = import_module('legacy_supervisor_upgrade')
    api = import_module('approved_updates')
    web_check = import_module('upgrade_web_check')
    h.require(set(FIXTURE_ASSETS) == set(legacy.tx.DASHBOARD), 'Signed fixture dashboard entries differ from updater')
    sources, protected_paths, ca, cert = provision(legacy.tx, reflector, checker, migration=migration)
    fixed = {path: snapshot(path) for path in protected_paths}
    payload_paths = [legacy.w.BIN, *(WEB / name for name in sources)]
    payload = {path: snapshot(path) for path in payload_paths}
    old_assets = {name: payload[WEB / name][0] for name in sources}
    other = {path: fixed[WEB.parent / path.lstrip('/')][0]
             for path in ('/urf/operator-local.txt', '/urf-fixture-other.txt')}
    initial = services()
    deadline = time.monotonic() + 90
    while not monitor_ready(initial[0][0], armed=True):
        h.require(time.monotonic() < deadline, 'Legacy fixture never reported healthy activation mode')
        time.sleep(1)
    armed_marker = h.private_snapshot(MARKER)
    armed_policy = h.private_snapshot(h.HEALTH_POLICY)
    h.require(armed_marker[0] == b'production-v1\n' and armed_policy[0] == ARMED_POLICY,
              'Fixture did not start with the requested activation marker and policy')

    def preserve(snapshots):
        h.require(not os.path.lexists(MANIFEST) and all(snapshot(path) == before for path, before in snapshots.items()),
                  'Changed protected Lighttpd files, configuration, TLS, software or unit fragments')

    dashboard(old_assets, other, ca, cert)
    with h.https_fixture(api, scratch, git, anchor, opt_in=OPT_IN) as (source, observe):
        web_checks = []

        class FixtureHost(entry['NativeHost']):
            def preflight(self):
                with upgrade_stage('bundle preflight', entry['UpgradeError']):
                    return super().preflight()

            def provision(self):
                with upgrade_stage('provision trusted updater', entry['UpgradeError']):
                    return super().provision()

            def verify_web(self):
                # Use the fixture CA without changing system trust. The real
                # probe still checks TLS identity, the Lighttpd process, the
                # exact installed bytes and the real proxied upgrade.
                installed = os.path.lexists(RECEIPT)
                stage = 'routing after install' if installed else 'routing before install'
                with upgrade_stage(stage, entry['UpgradeError']), patch.object(web_check, 'CA_BUNDLE', ca):
                    super().verify_web()
                web_checks.append(installed)

            def worker_command(self, command, *arguments):
                h.require(command == ('offer-lighttpd' if self.migrated is None else 'bootstrap-lighttpd'),
                          'Signed offer, supervisor migration and signed bootstrap ran out of order')
                with observe(command):
                    return fixture_worker(source.url, anchor, command, '--signing-key', str(self.publisher),
                                          '--expected-fingerprint', self.release.fingerprint, *arguments)

            migrated = None
            enrolled_status = None

            def migrate(self, plan):
                h.require(plan.removes_marker and not plan.creates_policy and services() == initial,
                          'Expected a still-running activation-capable supervisor with an explicit policy')
                floor = h.private_snapshot(h.CHANNEL / 'approval-floor.json')
                h.require(json.loads(floor[0]) == {'format': 1, 'number': '1', 'approval': first[1]},
                          'Exact signed approval was not verified before migration')
                actions = []
                dispatch = self.supervisor.lighttpd._systemctl

                def checked(action, unit, *args):
                    if action != 'show':
                        actions.append((action, unit, *args))
                        h.require(actions == expected[:len(actions)], 'Unexpected systemd action during migration')
                    output = dispatch(action, unit, *args)
                    if action == 'stop':
                        h.require(systemctl('show', '--property=ActiveState', '--value', SUPERVISOR).stdout.strip()
                                  == b'inactive', 'Supervisor was not stopped before changing policy')
                    return output

                expected = [(verb, SUPERVISOR, '--job-mode=ignore-dependencies') for verb in ('stop', 'start')]
                since = time.time()
                self.supervisor.lighttpd._systemctl = checked
                try:
                    with upgrade_stage('supervisor migration', entry['UpgradeError']):
                        super().migrate(plan)
                finally:
                    self.supervisor.lighttpd._systemctl = dispatch
                current = services()
                h.require(actions == expected and current[:2] == initial[:2]
                          and all(a != b for a, b in zip(current[2][:2], initial[2][:2]))
                          and current[2][2:] == initial[2][2:] and monitor_ready(current[0][0], since=since),
                          'Migration did not perform exactly one supervisor stop/start with fresh healthy monitor report')
                h.require(not os.path.lexists(MARKER) and h.private_snapshot(h.HEALTH_POLICY)[0] == MONITOR_POLICY
                          and not os.path.lexists(h.STATE / self.supervisor.ATTEMPT) and not os.path.lexists(RECEIPT)
                          and not os.path.lexists(h.CHANNEL / 'policy.json')
                          and h.private_snapshot(h.CHANNEL / 'approval-floor.json') == floor,
                          'Migration did not preserve enrollment state or change only the intended activation policy')
                backups = list(h.STATE.glob('legacy-supervisor-backup-*'))
                h.require(len(backups) == 1 and stat.S_IMODE(backups[0].lstat().st_mode) == 0o700,
                          'Expected one private migration backup')
                backup = backups[0]
                h.require(h.private_snapshot(backup / MARKER.name)[0] == armed_marker[0]
                          and h.private_snapshot(backup / h.HEALTH_POLICY.name)[0] == armed_policy[0]
                          and json.loads(h.private_snapshot(backup / 'result.json')[0]) == {'result': 'monitor-only'},
                          'Migration backup did not retain the prior activation state')
                preserve(fixed | payload)
                dashboard(old_assets, other, ca, cert)
                self.migrated = current
                print('[PASS] Pinned active supervisor stopped and started once in monitor-only mode; '
                      'reflector, Lighttpd and installed files preserved', flush=True)

            def bootstrap(self, candidate, approval):
                with upgrade_stage('signed installation', entry['UpgradeError']):
                    return super().bootstrap(candidate, approval)

            def enable_manual_timer(self):
                with upgrade_stage('manual timer activation', entry['UpgradeError']):
                    return super().enable_manual_timer()

            def _activate_timer(self):
                state = api.State()
                self.enrolled_status = json.loads(h.private_snapshot(h.CHANNEL / 'status.json')[0])
                receipt = h.sha(h.private_snapshot(RECEIPT)[0])
                policy = h.private_snapshot(h.CHANNEL / 'policy.json')
                h.require(json.loads(policy[0]) == {
                    'format': 1, 'installed': first[0], 'receipt': receipt, 'signing_key': api.public_key(git.public),
                    'mode': 'manual', 'layout': api.LIGHTTPD} and legacy.receipt_for_revision(first[0]) == receipt,
                    'Expected exact signed manual enrollment before enabling any timer')
                h.require(b'ConditionPathExists=' + os.fsencode(h.CHANNEL / 'policy.json') in
                          (UNITDIR / UPDATE_SERVICE).read_bytes().splitlines(),
                          'Update service is missing its installed-policy condition')
                with observe('manual timer bookkeeping', download=False), prevent_timer_transfer(state):
                    super()._activate_timer()
                h.require(json.loads(h.private_snapshot(h.CHANNEL / 'status.json')[0]) == self.enrolled_status
                          and h.private_snapshot(h.CHANNEL / 'policy.json') == policy,
                          'Timer unexpectedly changed the enrollment or published update status')

        with upgrade_stage('initialize bundle', entry['UpgradeError']):
            host = FixtureHost(root, release)
        with observe('cancelled archived upgrade', download=False):
            h.require(entry['upgrade'](host, release, lambda _: 'no', lambda _: None) is False,
                      'Cancelled bundle did not return without applying')
        h.require(services() == initial and h.private_snapshot(MARKER) == armed_marker
                  and h.private_snapshot(h.HEALTH_POLICY) == armed_policy
                  and not any(os.path.lexists(path) for path in (h.TRUSTED, h.CHANNEL, RECEIPT,
                                                                UNITDIR / TIMER, UNITDIR / UPDATE_SERVICE)),
                  'Cancellation changed activation, services or updater installation')
        preserve(fixed | payload)
        answers = []
        web_checks.clear()

        def confirm(prompt):
            answers.append(prompt)
            h.require(len(answers) == 1, 'Archived upgrade requested an unexpected second confirmation')
            return 'UPDATE'

        with upgrade_stage('confirmed upgrade orchestration', entry['UpgradeError']):
            h.require(entry['upgrade'](host, release, confirm, lambda _: None) is True and len(answers) == 1,
                      'Archived orchestration did not complete with one confirmation')
        h.require(web_checks == [False, True], 'Expected a real routing check before and after signed installation')
        current = services()
        h.require(host.migrated is not None and current[1:] == host.migrated[1:]
                  and all(a != b for a, b in zip(current[0][:2], host.migrated[0][:2]))
                  and current[0][2:] == host.migrated[0][2:] and monitor_ready(current[0][0]),
                  'Signed bootstrap did not restart only the reflector into verified health')
        preserve(fixed)
        h.require(legacy.w.BIN.read_bytes() == reflector + h.APPROVED
                  and not os.path.lexists(MARKER) and h.private_snapshot(h.HEALTH_POLICY)[0] == MONITOR_POLICY
                  and not any(os.path.lexists(h.CHANNEL / name) for name in ('bootstrap.json', 'attempt.json', 'request.json')),
                  'Signed bootstrap installed wrong bytes or left pending work')
        verify_backup(set(), old_assets | {'urfd-ng': payload[legacy.w.BIN][0]})
        dashboard(sources | {'js/admin.js': admin}, other, ca, cert)
        cfg = ConfigParser(interpolation=None)
        cfg.read_string(h.INI.read_text())
        port = cfg['Admin'].getint('Port')
        auth = h.request(port, cmd='auth', user='admin', **{'password': cfg['Admin']['Password']})
        h.require(auth.get('status') == 'ok', 'Existing Admin credentials no longer authenticate')
        status = h.request(port, cmd='software_update_status', token=auth['token'])
        # A completed installation is visible but not a new offer to approve.
        h.require(host.enrolled_status is not None
                  and status == dict(status='ok', availability='read_only', **host.enrolled_status),
                  'Authenticated Admin did not report the exact enrolled manual release')
        print('[PASS] Archived upgrade orchestration installed the exact signed release in manual mode; '
              'HTTPS and authenticated Admin preserved; timer bookkeeping produced no update transfer', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('prepare-packages', 'accept', 'accept-upgrade'))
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
    if args.mode == 'accept-upgrade':
        with tempfile.TemporaryDirectory(prefix='.urf-hosted-upgrade-', dir='/root') as scratch:
            exercise_upgrade(Path(scratch), reflector, checker)
        return
    api, tx = h.bootstrap()
    legacy = api.trusted_transaction(api.LIGHTTPD)
    fixture = provision(tx, reflector, checker)
    with tempfile.TemporaryDirectory(prefix='.approved-update-lighttpd-fixture-', dir=h.STATE) as scratch:
        exercise(api, tx, legacy, Path(scratch), reflector, checker, fixture)


if __name__ == '__main__':
    try:
        main()
    except (h.CheckFailed, UpgradeStageFailed) as exc:
        sys.exit(f'Hosted Lighttpd signed update acceptance: {exc}')
    except Exception as exc:
        sys.exit(f'Hosted Lighttpd signed update acceptance stopped: {type(exc).__name__} (private details omitted)')
