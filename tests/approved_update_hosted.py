"""Apply and roll back fixture-signed updates on the disposable native CI install only."""
import configparser
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib import import_module
import json
import os
from pathlib import Path
import platform
import pwd
import re
import runpy
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from threading import Thread
import time
from types import SimpleNamespace

# Python -I excludes the script directory; load the sibling fixture helper explicitly.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from approved_update_fixture import approve_fixture
sys.path.pop(0)

ROOT = Path(__file__).resolve().parents[1]
TRUSTED = Path('/usr/local/lib/urfd-ng')
INI = Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE = Path('/var/lib/urf-config-supervisor')
CHANNEL = STATE / 'approved-update'
EVIDENCE = STATE / 'approved-update-hosted-evidence'
APPROVED = b'\nURF999 signed CI artifact\n'
HEALTH_POLICY = STATE / 'health-policy.json'
OPT_IN = 'URF_APPROVED_UPDATE_HOSTED'
FIXTURE_TRUST = Path('/usr/local/share/ca-certificates/urf-approved-update-hosted-fixture.crt')
SYSTEM_CERTS = Path('/etc/ssl/certs')
TOOLS = ('approved_updates.py', 'approved_update_transaction.py', 'approved_update_sandbox.py',
         'approved_update_git.py', 'approved_update_identity.py', 'approved_update_lighttpd.py', 'maintenance.py', 'wizard.py',
         'configure.py', 'https_setup.py')
HOSTED_ENV = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
              'GITHUB_EVENT_NAME': 'workflow_dispatch', 'RUNNER_OS': 'Linux',
              'ImageOS': 'ubuntu24'}


class CheckFailed(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def command(*argv, cwd='/', env=None, check=True, timeout=20):
    if env is None:
        env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/', 'LC_ALL': 'C'}
    # Never echo subprocess streams (credentials and service logs stay private).
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout)
    if check:
        require(result.returncode == 0, f'{Path(argv[0]).name} {argv[1]} failed ({result.returncode})')
    return result


def require_hosted(opt_in):
    require(os.geteuid() == 0 and sys.flags.isolated and sys.dont_write_bytecode
            and os.environ.get(opt_in) == '1'
            and all(os.environ.get(k) == v for k, v in HOSTED_ENV.items()),
            'Explicitly opted-in GitHub-hosted Ubuntu 24.04 workflow_dispatch only (Python -I -B)')
    release = platform.freedesktop_os_release()
    require(release.get('ID') == 'ubuntu' and release.get('VERSION_ID') == '24.04'
            and Path('/proc/1/comm').read_text().strip() == 'systemd'
            and Path('/run/systemd/system').is_dir(), 'Ubuntu 24.04 and real systemd PID 1 required')


def hosted_install():
    require_hosted(OPT_IN)
    # Check ownership and the exact synthetic configuration before creating any host files.
    for path in (INI, HEALTH_POLICY):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == 0 and info.st_nlink == 1, 'Expected private fixture files')
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=('#', ';'))
    cfg.read_string(INI.read_text())
    exact = {'Names': {'Callsign': 'URF999', 'DashboardUrl': 'http://127.0.0.1:8080/'},
             'IP Addresses': {'IPv4Binding': '127.0.0.1', 'IPv4External': '127.0.0.1'},
             'Modules': {'Modules': 'ABC'}, 'CallingHome': {'Enable': 'false'}, 'DHT': {'Enable': 'false'},
             'Transcoder': {'Port': '0'},
             'Admin': {'Enable': 'true', 'BindingAddress': '127.0.0.1', 'Port': '10101', 'User': 'admin'},
             'WebSocket': {'Enable': 'true', 'BindingAddress': '127.0.0.1', 'Port': '10102'},
             **{section: {'Enable': 'false'} for section in ('XLXPeer', 'OpenBridge', 'MMDVMClient',
                  'DCSClient', 'DExtraClient', 'DPlusClient', 'YSFClient', 'SvxReflector')},
             # The URF999 fixture enables MMDVM, so the installer turns on the cached
             # RadioID directory for DMR IDs (fresh-install DMR lookup).
             'DMR ID DB': {'Mode': 'both', 'URL': 'https://radioid.net/static/user.csv', 'RefreshMin': '1440'},
             **{section: {'Mode': 'file'} for section in ('NXDN ID DB', 'YSF TX/RX DB')}}
    require(all(cfg.get(section, key, fallback=None) == expected for section, values in exact.items()
                for key, expected in values.items()) and cfg.get('Admin', 'Password', fallback=''),
            'Expected the fresh URF999 loopback native fixture')
    require(json.loads(HEALTH_POLICY.read_bytes()) == {'required_transcoder_sessions': 0,
            'required_bridge_names': [], 'activation_allowed': False}, 'Unexpected native health policy')
    return cfg


def bootstrap():
    require(not any(os.path.lexists(p) for p in (TRUSTED, CHANNEL, EVIDENCE)),
            'Existing signed updater files; use a fresh disposable install')
    # Copy only the same trusted modules checked by the installed entry point.
    # Do not install/start the timer or call the production-channel CLI.
    TRUSTED.mkdir(mode=0o755)
    TRUSTED.chmod(0o755)
    for name in TOOLS:
        with (TRUSTED / name).open('xb') as out:
            os.fchmod(out.fileno(), 0o644)
            out.write((ROOT / 'installer' / name).read_bytes())
    api = SimpleNamespace(**runpy.run_path(str(TRUSTED / 'approved_updates.py')))
    transaction = api.trusted_transaction()
    # Stock Ubuntu packages and AppArmor policy only. A denied sandbox is a test failure.
    git_sandbox = import_module('approved_update_git')
    for account in (transaction.sandbox.ACCOUNT, git_sandbox.ACCOUNT):
        try:
            pwd.getpwnam(account)
        except KeyError:
            command('/usr/sbin/useradd', '--system', '--user-group', '--no-create-home',
                    '--shell', '/usr/sbin/nologin', account)
        else:
            raise CheckFailed('An approved updater account already exists')
    return api, transaction


class FixtureGit:
    """Local-only SHA-1 repo and ephemeral SSH key; no checkout remote or credentials."""

    def __init__(self, scratch):
        self.repo = scratch / 'repo'
        self.repo.mkdir(mode=0o700)
        key = scratch / 'fixture-signing-key'
        self.public = key.with_suffix('.pub')
        self.env = {'PATH': '/usr/bin:/bin', 'HOME': str(scratch), 'LC_ALL': 'C',
                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_ALLOW_PROTOCOL': 'file', 'GIT_TERMINAL_PROMPT': '0'}
        command('/usr/bin/ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key,
                cwd=scratch, env=self.env)
        self.git('init', '-q', '--initial-branch=main', '--object-format=sha1', '--template=')
        for name, value in (('user.name', 'URF999 fixture'), ('user.email', 'urf999@example.test'),
                            ('gpg.format', 'ssh'), ('user.signingkey', str(key)),
                            ('core.hooksPath', '/dev/null')):
            self.git('config', name, value)

    def git(self, *args):
        return command('/usr/bin/git', *args, cwd=self.repo, env=self.env).stdout.strip().decode('ascii')

    def put(self, name, data):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def commit(self, label, number=None):
        self.git('add', '--', '.')  # Only this private, synthetic repository.
        self.git('commit', '-q', '-m', label)
        sha = self.git('rev-parse', 'HEAD')
        if number is None:
            return sha
        name = f'urf-update-{number}'
        approve_fixture(self.git, self.repo, name, label, sha)
        return sha, self.git('rev-parse', f'refs/tags/{name}')


FIXTURE_BUILD = b'''urfd: base-urfd.elf artifact-marker
\tcat base-urfd.elf artifact-marker > urfd
\tchmod 0755 urfd
inicheck: base-inicheck.elf artifact-marker
\tcat base-inicheck.elf artifact-marker > inicheck
\tchmod 0755 inicheck
'''
FAILED_BUILD = b'''urfd: startup-failure.c
\t$(CC) startup-failure.c -o urfd
''' + FIXTURE_BUILD[FIXTURE_BUILD.index(b'inicheck:'):]


def build_fixture(git, fixed_sources, reflector, checker):
    # Reuse the freshly compiled native ELF content, rather than spend two more
    # full C++ builds inside the CI budget. The signed shell recipes produce
    # byte-distinct artifacts (the ELF loader ignores the trailer). The first
    # candidate still runs the actual reflector and actual quiet checker.
    for name, path in fixed_sources.items():
        git.put(name, path.read_bytes())
    src = 'source/reflector/'
    admin_source = 'source/dashboard/js/admin.js'
    admin = (git.repo / admin_source).read_bytes()
    git.put(src + 'base-urfd.elf', reflector)
    git.put(src + 'base-inicheck.elf', checker)
    git.put(src + 'artifact-marker', b'')
    git.put(src + 'Makefile', FIXTURE_BUILD)
    git.put('source/config/urfd.mk', b'# Synthetic CI build configuration\n')
    base = git.commit('Fresh native artifacts')
    git.put(src + 'artifact-marker', APPROVED)
    admin += b'\n// Signed disposable Ubuntu acceptance asset.\n'
    git.put(admin_source, admin)
    updated = git.commit('Signed synthetic update', 1)
    return base, updated, admin


def broken_fixture(git, admin, *, number=2, startup_source=b'int main(void) { return 78; }\n'):
    # Build a valid but unusable service ELF and a real quiet checker so a
    # preflight refusal cannot be mistaken for rollback after service startup.
    git.put('source/reflector/Makefile', FAILED_BUILD)
    git.put('source/reflector/startup-failure.c', startup_source)
    git.put('source/reflector/artifact-marker', b'\nURF999 failed signed candidate\n')
    git.put('source/dashboard/js/admin.js', admin + b'// This failed asset must be rolled back.\n')
    return git.commit('Signed candidate with real startup failure', number)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private_snapshot(path):
    meta = path.lstat()
    require(stat.S_ISREG(meta.st_mode) and stat.S_IMODE(meta.st_mode) == 0o600
            and meta.st_uid == 0 and meta.st_nlink == 1, 'Private file permissions changed')
    return path.read_bytes(), meta.st_ino, meta.st_mtime_ns


def invocations(units):
    values = tuple(command('/usr/bin/systemctl', 'show', '--property=InvocationID', '--value', u)
                   .stdout.strip().decode('ascii') for u in units)
    require(all(len(value) == 32 and int(value, 16) for value in values), 'Expected live service invocations')
    return values


def request(port, *, cmd, **params):
    with socket.create_connection(('127.0.0.1', port), timeout=5) as client:
        client.sendall((json.dumps(dict(cmd=cmd, **params)) + '\n').encode())
        with client.makefile('rb') as stream:
            return json.loads(stream.readline(65536))


def queue(worker, cfg, target, installed):
    candidate, approval = target
    status = worker.poll(apply=True)
    require(status['phase'] == 'available' and status['installed'] == installed
            and (status['candidate'], status['approval']) == target,
            'Worker did not offer the exact signed fixture: ' + (worker.diagnostic or 'unexpected phase'))
    port = cfg['Admin'].getint('Port')
    auth = request(port, cmd='auth', user='admin', **{'password': cfg['Admin']['Password']})
    require(auth.get('status') == 'ok', 'Native fixture authentication failed')
    token = auth['token']
    actual = request(port, cmd='software_update_status', token=token)
    # Since the Admin offer gained verified release tags, a ready offer also
    # carries the approval's urf-update-N label; every other field is exact.
    tag = actual.pop('tag', None) if isinstance(actual, dict) else None
    require(isinstance(tag, str) and re.fullmatch(r'urf-update-[0-9]+', tag) is not None
            and actual == dict(status='ok', availability='ready', **status), 'Native Admin offer differs')
    actual = request(port, cmd='software_update_request', token=token, candidate=candidate, approval=approval,
                     confirmation='UPDATE')
    require(actual == {'status': 'ok', 'queued': True}, 'Native Admin did not queue the exact signed fixture')
    pending, stamp = worker.state.read('request.json')
    require(stamp is not None and pending == {'format': 1, 'candidate': candidate, 'approval': approval},
            'Native queue receipt differs')


def fixture_native(api, transaction):
    # Report only fixed categories from the hosted synthetic transaction, not
    # arbitrary adapter exception text, subprocess output or operator data.
    causes = {
        'Candidate build sandbox refused or failed': 'sandbox build',
        'Candidate build sandbox unavailable or timed out': 'sandbox build',
        'Candidate check sandbox refused or failed': 'configuration checker',
        'Candidate check sandbox unavailable or timed out': 'configuration checker',
        'Unexpected loaded systemd lifecycle hooks': 'loaded systemd unit contract',
        'Unexpected loaded systemd unit lifecycle': 'loaded systemd unit contract',
        'Unexpected loaded systemd start command': 'loaded systemd unit contract',
        'Managed systemd unit has changes or reload state cannot be confirmed': 'loaded systemd unit contract',
        'Startup health check failed': 'baseline health',
    }

    class FixtureNative(api.Native):
        def apply(self, *args, **kwargs):
            try:
                return super().apply(*args, **kwargs)
            except api.LateNativeBlock as exc:
                cause = causes.get(str(exc), 'other native preflight check')
                print(f'Hosted synthetic fixture refused before writes: {cause}', flush=True)
                raise

    return FixtureNative(transaction)


def apply_and_rollback(api, tx, scratch, cfg):
    m, w = tx.m, tx.w
    files = tx.installed_files()
    require(m.verify(files) == files, 'Fresh installer manifest did not verify')
    m.baseline()
    native = fixture_native(api, tx)
    git = FixtureGit(scratch)
    bin_before, check_before = w.BIN.read_bytes(), w.CHECK.read_bytes()
    fixed = {'supervisor': w.SUP, 'engine': w.STATE / 'activation-engine.py',
             **{name: w.WEB / name for name in tx.DASHBOARD}}
    base, update, admin = build_fixture(git, {src: fixed[key] for key, src in tx.FIXED_SOURCE.items()},
                                        bin_before, check_before)
    with https_fixture(api, scratch, git, base, opt_in=OPT_IN) as (source, observe):
        operator = {path: private_snapshot(path) for path in (INI, HEALTH_POLICY)}
        initial_services = invocations(w.UNITS)
        initial_receipt = m.digest(m.MANIFEST)
        worker = api.Worker(api.State(), source, native)
        worker.configure(base, api.public_key(git.public), 'manual')
        require(worker.policy()['receipt'] == initial_receipt, 'Enrollment did not pin the fresh manifest')
        with observe('Managed Admin offer'):
            queue(worker, cfg, update, base)
        require(invocations(w.UNITS) == initial_services and m.digest(m.MANIFEST) == initial_receipt,
                'Checking and queuing restarted services or changed the enrolled manifest')
        with observe('Managed approved update'):
            result = worker.poll(apply=True)
        require(result['phase'] == 'updated' and (result['candidate'], result['approval']) == update
                and result['installed'] == update[0], 'Signed update did not apply: ' +
                (worker.diagnostic or 'unexpected status'))
        require(w.BIN.read_bytes() == bin_before + APPROVED and w.CHECK.read_bytes() == check_before + APPROVED
                and (w.WEB / 'js/admin.js').read_bytes() == admin, 'Signed artifacts do not match installed bytes')
        m.baseline()
        w.verify_dashboard(w.WEB)
        applied_services = invocations(w.UNITS)
        require(all(a != b for a, b in zip(initial_services, applied_services)), 'Not all units restarted on apply')
        manifest = m.MANIFEST.read_bytes()
        policy = worker.policy()
        require(m.verify(files) == files and policy['installed'] == update[0]
                and native.receipt() == policy['receipt'] == sha(manifest) != initial_receipt,
                'Updated manifest or enrolled receipt differs')
        require(worker.attempt() is None and worker.state.read('request.json')[1] is None,
                'Completed transaction left a journal or queued request')
        require(all(private_snapshot(p) == before for p, before in operator.items()), 'Apply changed private operator files')
        print('[PASS] Signed Git HTTPS update replaced real artifacts, restarted systemd units '
              'and preserved private files after Admin approval', flush=True)

        failed = broken_fixture(git, admin)
        with observe('Managed rollback candidate offer'):
            queue(worker, cfg, failed, update[0])
        snapshot = {p: p.read_bytes() for p in (*files, m.MANIFEST)}
        enrolled = private_snapshot(CHANNEL / 'policy.json')
        backups = set(STATE.glob('maintenance-backup-*'))
        since = int(time.time())
        with observe('Managed rollback candidate apply'):
            result = worker.poll(apply=True)
        expected = {'format': 1, 'installed': update[0], 'candidate': failed[0], 'approval': failed[1], 'phase': 'failed'}
        attempt = worker.attempt()
        if attempt is None:
            raise CheckFailed('Failed startup did not retain a maintenance journal')
        require(all(result[key] == value and attempt[key] == value for key, value in expected.items())
                and attempt['prior_receipt'] == policy['receipt'] and attempt['checkpoint'] is not None,
                'Failed startup did not retain the exact attempted revision and approval: ' +
                (worker.diagnostic or 'unexpected status'))
        journal = private_snapshot(CHANNEL / 'attempt.json')
        events = command('/usr/bin/journalctl', '--quiet', '--unit=urfd-ng.service', '--no-pager',
                         f'--since=@{since}', '--grep=status=78/CONFIG', check=False)
        require(events.returncode == 0 and b'status=78/CONFIG' in events.stdout,
                'Systemd did not record the deliberately failing candidate executable')
        require(all(p.read_bytes() == previous for p, previous in snapshot.items()) and m.verify(files) == files
                and native.receipt() == policy['receipt'], 'Rollback did not restore the exact software and manifest')
        require(all(private_snapshot(p) == before for p, before in operator.items())
                and private_snapshot(CHANNEL / 'policy.json') == enrolled, 'Rollback changed private operator or enrollment files')
        new = set(STATE.glob('maintenance-backup-*')) - backups
        require(len(new) == 1, 'Expected one private rollback snapshot')
        backup = new.pop()
        require(attempt['checkpoint']['backup'] == backup.name, 'Journal does not name the exact rollback backup')
        info = backup.lstat()
        require(info.st_uid == 0 and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700,
                'Rollback backup directory is not private')
        protected = snapshot | {path: before[0] for path, before in operator.items()}
        require(all(private_snapshot(backup / p.relative_to('/'))[0] == before for p, before in protected.items()),
                'Rollback backup differs from pre-failure installation')
        m.baseline()
        w.verify_dashboard(w.WEB)
        recovered_services = invocations(w.UNITS)
        require(all(a != b for a, b in zip(applied_services, recovered_services)), 'Not all units restarted on rollback')
        with observe('Managed failed journal blocks retry', download=False):
            again = worker.poll(apply=True)
        require(all(again[key] == value for key, value in expected.items())
                and private_snapshot(CHANNEL / 'attempt.json') == journal
                and worker.state.read('request.json')[1] is None
                and invocations(w.UNITS) == recovered_services
                and set(STATE.glob('maintenance-backup-*')) == backups | {backup},
                'A failed update was retried or its inspection journal was changed')
        with observe('Managed reconcile verified rollback', download=False):
            worker.reconcile(update[0])
        require(worker.attempt() is None and worker.policy() == policy
                and worker.state.read(f'retired-{failed[0]}.json')[0] == attempt
                and invocations(w.UNITS) == recovered_services,
                'Managed reconciliation did not verify and retire the failed candidate without a restart')
        print('[PASS] Real systemd startup failure restored software, receipt and services; private journal blocked retry',
              flush=True)


def loopback_certificates(root):
    ca = root / 'fixture-ca.crt'
    cert = root / 'fixture-server.crt'
    key = root / 'fixture-server.key'
    ca_key = root / 'fixture-ca.key'
    csr = root / 'fixture-server.csr'
    command('/usr/bin/openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-noenc', '-days', '1',
            '-keyout', ca_key, '-out', ca, '-subj', '/CN=URF999 CI loopback CA',
            '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0',
            '-addext', 'keyUsage=critical,keyCertSign',
            '-addext', 'nameConstraints=critical,permitted;IP:127.0.0.1/255.255.255.255,excluded;DNS:.')
    command('/usr/bin/openssl', 'req', '-new', '-newkey', 'rsa:2048', '-noenc', '-keyout', key, '-out', csr,
            '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
            '-addext', 'extendedKeyUsage=serverAuth')
    command('/usr/bin/openssl', 'x509', '-req', '-in', csr, '-CA', ca, '-CAkey', ca_key,
            '-days', '1', '-copy_extensions', 'copy', '-out', cert)
    ca_key.unlink()
    return ca, cert, key


class FixtureHTTPServer(HTTPServer):
    handler_failed = False
    ca_rejections = 0

    def __init__(self, context, handler):
        self.context = context
        super().__init__(('127.0.0.1', 0), handler)

    def get_request(self):
        request, peer = super().get_request()
        try:
            # Bound stalled TLS handshakes and requests so shutdown can finish.
            request.settimeout(10)
            return self.context.wrap_socket(request, server_side=True), peer
        except OSError as exc:
            request.close()
            if isinstance(exc, ssl.SSLError) and exc.reason == 'TLSV1_ALERT_UNKNOWN_CA':
                self.ca_rejections += 1
            raise

    def handle_error(self, request, client_address):
        # A disconnected peer may reset the TLS socket during a response.
        if not isinstance(sys.exception(), (ConnectionError, ssl.SSLError)):
            self.handler_failed = True


def https_fixture_handler(git, peers):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def reply(self, kind, *args, body=b''):
            # Match the client side of this established IPv4 connection; the
            # systemd DynamicUser range is 61184..65519 (systemd.exec).
            local = f'0100007F:{self.client_address[1]:04X}'
            remote = f'0100007F:{self.connection.getsockname()[1]:04X}'
            uid = -1
            for row in Path('/proc/net/tcp').read_text().splitlines()[1:]:
                fields = row.split()
                if fields[1:4] == [local, remote, '01']:
                    uid = int(fields[7])
                    break
            peers.append((self.command, uid))
            payload = subprocess.run(['/usr/bin/git', 'upload-pack', '--stateless-rpc', *args, str(git.repo)],
                                     input=body, capture_output=True, cwd=git.repo, env=git.env,
                                     check=True, timeout=10).stdout
            if kind == 'advertisement':
                payload = b'001e# service=git-upload-pack\n0000' + payload
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-git-upload-pack-' + kind)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != '/fixture.git/info/refs?service=git-upload-pack':
                self.send_error(404)
                return
            self.reply('advertisement', '--advertise-refs')

        def do_POST(self):
            size = int(self.headers.get('Content-Length', '0'))
            if self.path != '/fixture.git/git-upload-pack' or not 0 < size <= 1024:
                self.send_error(400)
                return
            self.reply('result', body=self.rfile.read(size))

    return Handler


@contextmanager
def https_fixture(api, scratch, git, anchor, *, opt_in):
    """Serve the acceptance repo through the worker's real HTTPS transport."""
    require_hosted(opt_in)
    trust = FIXTURE_TRUST
    pem = SYSTEM_CERTS / (trust.stem + '.pem')
    require(not os.path.lexists(trust) and not os.path.lexists(pem), 'Existing fixture CA; refusing overwrite')
    ca, cert, key = loopback_certificates(scratch)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    # Only change the system TLS store, not any application-specific stores.
    hooks = scratch / 'empty-ca-hooks'
    hooks.mkdir(mode=0o700)

    def refresh_trust():
        command('/usr/sbin/update-ca-certificates', '--hooksdir', hooks, timeout=60)

    peers = []
    with FixtureHTTPServer(context, https_fixture_handler(git, peers)) as server:
        source = api.GitSource(f'https://127.0.0.1:{server.server_port}/fixture.git')
        pin = api.public_key(git.public)

        @contextmanager
        def observe(label, *, download=True):
            start = len(peers)
            yield
            requests = peers[start:]
            expected = ['GET', 'POST', 'GET'] if download else []
            require(not server.handler_failed and [method for method, _ in requests] == expected
                    and all(61184 <= uid <= 65519 for _, uid in requests),
                    f'{label}: unexpected Git HTTPS traffic or non-DynamicUser socket')

        def require_untrusted():
            rejections = server.ca_rejections
            with observe('untrusted TLS probe', download=False), tempfile.TemporaryDirectory(dir=scratch) as temp:
                try:
                    source.discover(Path(temp), anchor, pin)
                except api.Blocked:
                    require(server.ca_rejections > rejections, 'No TLS alert for the untrusted fixture CA')
                else:
                    raise CheckFailed('The isolated download did not reject the untrusted certificate')

        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            require_untrusted()
            # Temporarily add only the short-lived, loopback fixture CA to the
            # stock trust store; the service retains normal TLS verification.
            out = trust.open('xb')
            try:
                with out:
                    os.fchmod(out.fileno(), 0o644)
                    out.write(ca.read_bytes())
                refresh_trust()
                yield source, observe
            finally:
                trust.unlink(missing_ok=True)
                # A normal refresh rebuilds the bundle but may leave dangling
                # links. Remove only links to this fixture, not the stock store.
                try:
                    for link in SYSTEM_CERTS.iterdir():
                        if link.is_symlink() and Path(os.readlink(link)) in (pem, Path(pem.name)):
                            link.unlink()
                    if pem.is_symlink() and Path(os.readlink(pem)) == trust:
                        pem.unlink()
                finally:
                    refresh_trust()
            require_untrusted()
        finally:
            server.shutdown()
            thread.join(5)
    print('[PASS] Real isolated Git HTTPS rejected the fixture CA before trust and after cleanup', flush=True)


def main():
    cfg = hosted_install()
    os.umask(0o077)
    api, tx = bootstrap()
    # /tmp is sticky and not a trusted parent on a native host. Keep fixture
    # sources, signing key and worker checkout under a root-private ancestor.
    with tempfile.TemporaryDirectory(prefix='.approved-update-fixture-', dir=STATE) as directory:
        apply_and_rollback(api, tx, Path(directory), cfg)
    # Retain the retired attempt as evidence without leaving an enrolled channel
    # active while existing manual update and uninstall acceptance continue.
    CHANNEL.rename(EVIDENCE)


if __name__ == '__main__':
    try:
        main()
    except CheckFailed as exc:
        sys.exit(f'Hosted signed update acceptance: {exc}')
    except Exception as exc:
        sys.exit(f'Hosted signed update acceptance stopped: {type(exc).__name__} (private details omitted)')
