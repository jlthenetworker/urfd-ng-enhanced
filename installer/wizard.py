#!/usr/bin/env python3
"""URFD-NG Enhanced native installer. Run without options in a terminal to choose a setup type."""
import argparse
import getpass
import hashlib
from http.client import HTTPConnection
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import warnings
from typing import NotRequired, TypedDict
from configure import generate, PORTS, validate_admin_password
import https_setup as tls

ROOT = Path(__file__).resolve().parents[1]
UPDATE_PUBLISHER_KEY = ROOT / 'installer' / 'update-publisher.pub'
UPDATE_PUBLISHER_FINGERPRINT = 'SHA256:pP1tA9wp+lzQV9l6Ks2x87AJCUoRBgemzwyUEO6sryo'
DATA = Path('/usr/local/etc/urfd-ng')
STATE = Path('/var/lib/urf-config-supervisor')
WEB = Path('/usr/local/share/urfd-ng/dashboard')
BIN = Path('/usr/local/bin/urfd-ng')
CHECK = Path('/usr/local/bin/urfd-inicheck')
SUP = Path('/usr/local/sbin/urf-config-supervisor')
NGCONF = Path('/etc/urf-review-nginx.conf')
UNITDIR = Path('/etc/systemd/system')
UNITS = ('urfd-ng.service', 'urf-review-web.service', 'urf-config-supervisor.service')
PKGS = 'build-essential nlohmann-json3-dev libcurl4-gnutls-dev libopus-dev libssl-dev libwebsockets-dev pkg-config python3 iproute2 nginx time'
UPDATER_PKGS = 'bubblewrap libseccomp2 curl openssh-client util-linux'
SERVICE_POLICY = Path('/usr/sbin/policy-rc.d')
REFLECTOR_UNIT = '''[Unit]
Description=Enhanced URF reflector (native review)
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/local/bin/urfd-ng /usr/local/etc/urfd-ng/urfd.ini
Restart=on-failure
RestartSec=3
UMask=0077
[Install]
WantedBy=multi-user.target
'''
WEB_UNIT = '''[Unit]
Description=Enhanced URF dashboard
After=network.target urfd-ng.service
[Service]
Type=simple
ExecStart=/usr/sbin/nginx -c /etc/urf-review-nginx.conf -g 'daemon off;'
ExecReload=/usr/sbin/nginx -t -c /etc/urf-review-nginx.conf
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
'''
NGINX = '''user www-data;
worker_processes 1;
pid /run/urf-review-nginx.pid;
error_log stderr;
events { worker_connections 128; }
http {
    include /etc/nginx/mime.types;
    access_log off;
    server {
        listen 127.0.0.1:8080;
        server_name localhost;
        root /usr/local/share/urfd-ng/dashboard;
        index index.html;
        location / { add_header Cache-Control "no-store" always; try_files $uri $uri/ =404; }
        location = /ws {
            proxy_pass http://127.0.0.1:10102;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "upgrade";
            # Trust only the TCP peer seen by our proxy, never a client-supplied XFF.
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header Host $http_host;
            # Dashboard-only WebSocket: reject cross-origin and missing-origin requests.
            if ($http_origin != "$scheme://$http_host") { return 403; }
            proxy_read_timeout 120s;
        }
    }
}
'''

def ask(label, default=''):
    answer = input(f'{label}' + (f' [{default}]' if default else '') + ': ').strip()
    return answer or default


def ask_valid(label, check, default=''):
    """Ask until check() accepts the answer; explain each rejection and re-ask the same step."""
    while True:
        answer = ask(label, default)
        try:
            return check(answer)
        except ValueError as exc:
            print(f'Invalid entry: {exc} Please try again.')


def ask_yes_no(label, default='no'):
    def check(answer):
        answer = answer.lower()
        if answer in ('yes', 'y'):
            return True
        if answer in ('no', 'n'):
            return False
        raise ValueError('Enter yes or no.')
    return ask_valid(label, check, default)


def check_callsign(answer):
    answer = answer.upper()
    if not re.fullmatch('URF[A-Z0-9]{3}', answer):
        raise ValueError('The reflector identity must be URF followed by exactly three letters or digits, for example URF123.')
    return answer


def check_modules(answer):
    answer = answer.upper().replace(',', '').replace(' ', '')
    if not re.fullmatch('[A-Z]{1,26}', answer):
        raise ValueError('Enter one or more module letters A–Z, for example ABCD.')
    if len(set(answer)) != len(answer):
        raise ValueError('Each module letter may be entered only once.')
    return answer


def check_protocols(answer):
    names = {name.lower(): name for name in PORTS}
    entered = [x.strip() for x in answer.split(',') if x.strip()]
    if not entered:
        raise ValueError('Enter at least one protocol.')
    unknown = [x for x in entered if x.lower() not in names]
    if unknown:
        raise ValueError('Unknown protocol ' + ', '.join(unknown) + '. Choose from: ' + ', '.join(PORTS) + '.')
    protocols = tuple(names[x.lower()] for x in entered)
    if len(set(protocols)) != len(protocols):
        raise ValueError('Each protocol may be listed only once.')
    return protocols


def check_reflector_id(name, maximum):
    def check(answer):
        if not answer.isdecimal() or not 1 <= int(answer) <= maximum:
            raise ValueError(f'The {name} reflector ID must be a whole number from 1 to {maximum}.')
        return int(answer)
    return check


def check_public_ipv4(answer):
    try:
        address = ipaddress.IPv4Address(answer)
    except ValueError:
        raise ValueError('Enter an IPv4 address as four numbers from 0 to 255 separated by dots.') from None
    if not address.is_global or address.is_multicast:
        raise ValueError(f'{address} is not a public (globally routable) unicast IPv4 address.')
    return str(address)


def check_https_host(answer):
    answer = answer.lower().rstrip('.')
    try:
        tls.validate_host(answer)
    except ValueError:
        raise ValueError('Enter a public DNS hostname such as reflector.example.com (no https:// or path).') from None
    return answer


def check_https_email(answer):
    try:
        tls.validate_email(answer)
    except ValueError:
        raise ValueError('Enter a contact email address such as you@example.com.') from None
    return answer

class InstallOptions(TypedDict):
    callsign: str
    url: str
    modules: str
    protocols: tuple[str, ...]
    p25_id: int | None
    nxdn_id: int | None
    mmdvm_default_module: str | None
    mmdvm_require_auth: bool
    bind: NotRequired[str]
    external: NotRequired[str]


def collect(mmdvm_default_module: str | None = None, mmdvm_require_auth: bool = False) -> InstallOptions:
    print('\nURFD-NG Enhanced — native installation wizard')
    print('Fresh installations only. The setup type controls whether radio and the dashboard are reachable from other hosts.')
    while True:
        # Each answer is checked as it is entered so a mistake re-asks only that step.
        call = ask_valid('Reflector identity (URF + three letters/digits)', check_callsign)
        modules = ask_valid('Enabled modules A–Z', check_modules, 'A')
        print('Available protocols: ' + ', '.join(PORTS))
        protocols = ask_valid('Comma-separated protocols', check_protocols, 'M17')
        p25_id = ask_valid('P25 reflector ID (1–16777215)', check_reflector_id('P25', 16777215)) if 'P25' in protocols else None
        nxdn_id = ask_valid('NXDN reflector ID (1–65535)', check_reflector_id('NXDN', 65535)) if 'NXDN' in protocols else None
        try:
            options = InstallOptions(callsign=call,url='http://127.0.0.1:8080/',modules=modules,protocols=protocols,
                                     p25_id=p25_id, nxdn_id=nxdn_id,
                                     mmdvm_default_module=mmdvm_default_module,mmdvm_require_auth=mmdvm_require_auth)
            # Validate without displaying or persisting any generated credentials.
            generate(**options)
            if 'MMDVM' in protocols and mmdvm_default_module is None:
                # Keep existing stdin-driven installations compatible. Use the flag for scripted overrides.
                chosen = 'D' if 'D' in modules else modules[0]
                if sys.stdin.isatty():
                    while True:
                        reply = ask(f'Default module for new MMDVM hotspots ({modules} or none)', chosen)
                        if reply.lower() == 'none':
                            chosen = 'none'
                            break
                        if len(reply) == 1 and reply.upper() in modules:
                            chosen = reply.upper()
                            break
                        print(f'Invalid entry: choose one of the enabled modules ({modules}) or none. Please try again.')
                options['mmdvm_default_module'] = chosen
            return options
        except ValueError as exc:
            # Only combinations of otherwise valid answers (or command-line flags) reach here.
            print('Invalid selection:', exc)
            print('Please enter the reflector settings again.')

def write_new(path, data, mode=0o600):
    fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as f:
        f.write(data.encode() if isinstance(data,str) else data)
        f.flush(); os.fsync(f.fileno())

def preview(options, dest):
    files = generate(**options)
    dest.mkdir(mode=0o700, exist_ok=False)
    for name, body in files.items(): write_new(dest/name, body)
    write_new(dest/'reflector.service.example',REFLECTOR_UNIT)
    write_new(dest/'web.service.example',WEB_UNIT)
    write_new(dest/'nginx.conf.example',NGINX)
    print('Private preview directory created:',dest)
    print('Nothing installed. Credentials are in the private urfd.ini; never publish this directory.')
    return files

def run(*args, **kw):
    return subprocess.run(args, check=True, timeout=kw.pop('timeout',120), **kw)

def assert_fresh():
    if os.geteuid()!=0: raise RuntimeError('Native installation requires administrator access')
    osinfo = Path('/etc/os-release').read_text()
    if 'ID=ubuntu\n' not in osinfo and 'ID="ubuntu"\n' not in osinfo: raise RuntimeError('Fresh Ubuntu VM only')
    if not Path('/run/systemd/system').is_dir(): raise RuntimeError('Running systemd required')
    paths = [DATA,STATE,WEB.parent,BIN,CHECK,SUP,NGCONF,Path('/run/urf-review-nginx.pid'),Path('/usr/local/etc/urfd'),Path('/usr/local/bin/urfd'),Path('/usr/local/bin/tcd')]
    paths += [UNITDIR/u for u in UNITS]
    if any(os.path.lexists(p) for p in paths): raise RuntimeError('Existing installation or destination detected; refusing overwrite')
    for unit in (*UNITS,'urfd.service','tcd.service','tcd-ng.service','mrefd.service'):
        result = subprocess.run(['systemctl','show',unit,'-p','LoadState','--value'],capture_output=True,text=True,timeout=10)
        if result.stdout.strip()!='not-found': raise RuntimeError('Existing or uncertain service: '+unit)
    for port in (8080,10101,10102):
        with socket.socket() as sock: sock.bind(('127.0.0.1',port))

def ensure_prerequisites(*, approved_updates=False):
    missing = []
    packages = PKGS + (' ' + UPDATER_PKGS if approved_updates else '')
    for package in packages.split():
        status = subprocess.run(['/usr/bin/dpkg-query', '-W', '-f=${db:Status-Status}', package],
                                capture_output=True, text=True, timeout=10)
        if status.returncode != 0 or status.stdout != 'installed':
            missing.append(package)
    if missing:
        print('Installing missing prerequisites from configured APT repositories: ' + ' '.join(missing), flush=True)
        # Never let package installation start the stock public nginx site.
        # Do not replace a VM's existing service policy, even a dangling symlink.
        policy_created = False
        try:
            run('/usr/bin/apt-get', 'update', timeout=300, umask=0o022)
            if 'nginx' in missing:
                try:
                    with SERVICE_POLICY.open('xb') as policy:
                        policy_created = True
                        policy.write(b'#!/bin/sh\nexit 101\n')
                    SERVICE_POLICY.chmod(0o755)
                except FileExistsError as exc:
                    raise RuntimeError('Existing package service policy; refusing to auto-install nginx. '
                                       'Use a fresh VM or preinstall nginx with its default service disabled.') from exc
            try:
                run('/usr/bin/apt-get', 'install', '-y', *missing, timeout=600, umask=0o022)
            finally:
                if policy_created:
                    # APT may have enabled the unit even though startup was denied.
                    status = run('systemctl', 'show', 'nginx.service', '-p', 'LoadState', '--value', capture_output=True, text=True)
                    if status.stdout.strip() != 'not-found':
                        run('systemctl', 'disable', '--now', 'nginx.service')
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError('Could not prepare prerequisites. Check the APT or systemctl error above, then rerun setup.') from exc
        finally:
            if policy_created:
                SERVICE_POLICY.unlink()
    for exe in ('make','g++','pkg-config','ss','/usr/sbin/nginx','/usr/bin/time'):
        if not shutil.which(exe): raise RuntimeError('Missing prerequisite after package check: '+exe)
    if not Path('/etc/nginx/mime.types').is_file(): raise RuntimeError('nginx mime.types missing')

def require_password_terminal():
    if 'SUDO_UID' in os.environ:
        raise RuntimeError('For hidden Admin password entry, run ./setup.sh without sudo from your login shell and let setup request elevation.')


def choose_admin_password():
    require_password_terminal()
    print('Choose a unique password for the web Admin portal (user: admin). Typing is hidden.')
    while True:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                password = getpass.getpass('New Admin password: ')
                try:
                    validate_admin_password(password)
                except ValueError as exc:
                    print(f'Invalid entry: {exc} Please try again.')
                    continue
                confirmation = getpass.getpass('Confirm Admin password: ')
        except getpass.GetPassWarning:
            raise RuntimeError('Cannot read the Admin password without echo; rerun from a working terminal.') from None
        except (EOFError, KeyboardInterrupt):
            raise RuntimeError('Admin password entry cancelled; nothing installed.') from None
        if password == confirmation:
            return password
        print('Admin passwords do not match; please enter the new password again.')


def peer_uid(conn):
    credentials = struct.Struct('3i')
    return credentials.unpack(conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))[1]


def elevate_install(args):
    # sudo can record terminal input even when echo is disabled. Collect the
    # password first, then send it to the root wizard over a local socket only.
    password = choose_admin_password().encode('ascii')
    name = 'urfd-admin-' + secrets.token_hex(16)
    sudo = '/usr/bin/sudo'
    command = [sudo, '--', '/usr/bin/python3', str(ROOT/'installer/wizard.py'),
               *args, '--admin-password-socket', name]
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind('\0' + name)
        listener.listen(1)
        listener.settimeout(0.25)
        print('Installation needs administrator access. sudo may ask for your system password.', flush=True)
        try:
            child = subprocess.Popen(command)
        except FileNotFoundError:
            raise RuntimeError('sudo is not installed; an administrator must run setup.sh') from None
        with child:
            try:
                while child.poll() is None:
                    try:
                        peer, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with peer:
                        if peer_uid(peer) != 0:
                            continue
                        peer.settimeout(5)
                        peer.sendall(password)
                        break
                listener.close()
                del password
                return child.wait()
            except KeyboardInterrupt:
                listener.close()
                # sudo relays process-sent SIGINT to the command. Remain attached
                # while the installer stops, even if interrupted again.
                try:
                    child.send_signal(signal.SIGINT)
                except PermissionError:
                    print('Could not forward the interrupt; waiting for the installer to exit.', file=sys.stderr)
                while True:
                    try:
                        return child.wait()
                    except KeyboardInterrupt:
                        continue


def admin_handoff_uid(name):
    uid = os.environ.get('SUDO_UID', '')
    if os.geteuid() != 0 or not uid.isdecimal() or not int(uid) or not re.fullmatch(r'urfd-admin-[0-9a-f]{32}', name):
        raise RuntimeError('Invalid Admin password handoff; rerun setup from your login shell.')
    return int(uid)


def receive_admin_password(name):
    uid = admin_handoff_uid(name)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
            peer.settimeout(5)
            peer.connect('\0' + name)
            if peer_uid(peer) != uid:
                raise RuntimeError('Wrong peer for the Admin password handoff; nothing installed.')
            password = peer.recv(129).decode('ascii')
        validate_admin_password(password)
    except (OSError, ValueError):
        raise RuntimeError('Admin password handoff failed; nothing installed.') from None
    return password


def verify_dashboard(dashboard, *, port=8080):
    """Confirm the private listener serves this installation's browser entry points."""
    assets = ('js/dashboard.js', 'js/admin.js')
    server = HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        for name in ('index.html', *assets):
            expected = (dashboard / name).read_bytes()
            if not expected or (name == 'index.html' and not all(asset.encode() in expected for asset in assets)):
                raise RuntimeError('Incomplete installed dashboard: ' + name)
            server.request('GET', '/' if name == 'index.html' else '/' + name)
            with server.getresponse() as response:
                if response.status != 200 or response.read(len(expected) + 1) != expected:
                    raise RuntimeError('Installed dashboard HTTP check failed: ' + name)
    finally:
        server.close()


def check_updater_units(units, *, installed=False, partial=False):
    for unit in units:
        try:
            result = run('/usr/bin/systemctl', 'show', unit, '--all',
                         '--property=LoadState,ActiveState,UnitFileState,Job,FragmentPath,DropInPaths',
                         capture_output=True, text=True, timeout=10)
        except subprocess.CalledProcessError as exc:
            if installed or exc.returncode != 1:
                raise
            result = exc
        output = result.stdout
        if not isinstance(output, str):
            raise RuntimeError('Could not read updater unit state: ' + unit)
        fields = {}
        for line in output.splitlines():
            name, sep, value = line.partition('=')
            if not sep or name in fields:
                raise RuntimeError('Unexpected updater unit state: ' + unit)
            fields[name] = value
        expected = {'LoadState': 'not-found', 'UnitFileState': '', 'FragmentPath': ''}
        if installed or (partial and fields.get('LoadState') == 'loaded'):
            expected.update(LoadState='loaded', FragmentPath=str(UNITDIR/unit),
                            UnitFileState='disabled' if unit.endswith('.timer') else 'static')
        if (fields.get('ActiveState') != 'inactive' or fields.get('Job', '') not in ('', '0')
                or fields.get('DropInPaths') or any(fields.get(k, '') != v for k, v in expected.items())
                or (not installed and not partial and os.path.lexists(UNITDIR/unit))):
            raise RuntimeError('Existing or uncertain updater service: ' + unit)


def fresh_updater():
    import approved_update_transaction as transaction
    from approved_updates import Native, State, Worker
    return Worker(State(), None, Native(transaction))


def enroll_fresh_updater(revision, pin, *, receipt=None, resume=False):
    import upgrade_provision as provisioning

    def provision():
        check_updater_units(provisioning.UNITS, partial=True)
        provisioning.provision(ROOT)
        run('/usr/bin/systemctl', 'daemon-reload')
        check_updater_units(provisioning.UNITS, installed=True)

    fresh_updater().finish_fresh_enrollment(revision, pin, provision, receipt=receipt, resume=resume)


def start_fresh_updater_timer():
    timer = 'urf-approved-update.timer'
    systemctl = '/usr/bin/systemctl'
    try:
        run(systemctl, 'enable', '--now', timer)
        run(systemctl, 'is-enabled', '--quiet', timer)
        run(systemctl, 'is-active', '--quiet', timer)
    except (OSError, subprocess.SubprocessError) as exc:
        try:
            run(systemctl, 'disable', '--now', timer)
        except (OSError, subprocess.SubprocessError):
            cleanup = 'Could not stop and disable the timer; inspect its state on the host.'
        else:
            cleanup = 'Requested timer stop and disable; inspect the systemd error above.'
        raise RuntimeError('Reflector was installed and manual enrollment completed, but timer activation failed. '
                           + cleanup + ' Do not rerun the fresh installer.') from exc


def run_approved_snapshot(args, revision, key, *, identity=None):
    from approved_updates import clean_env, trusted_parents
    from fresh_update_source import root_owned_clone, snapshot

    if os.geteuid() != 0:
        raise RuntimeError('Fresh updater opt-in and recovery need a root login on the native host.')
    if identity is not None and root_owned_clone(ROOT):
        # Issue #35: a sudo-made clone (for example in /opt) is read by root's
        # hardened Git, not by the login user, so Git's ownership check holds.
        identity = None
    if identity is None:
        trusted_parents(ROOT / '.git')
    # Re-import the wizard and every local helper from the private snapshot.
    # The outer installer is only the trusted launcher, not a build input.
    with snapshot(ROOT, revision, identity=identity) as source:
        snapshot_key = (source / 'installer' / UPDATE_PUBLISHER_KEY.name
                        if key == UPDATE_PUBLISHER_KEY else key.absolute())
        env = clean_env(source.parent, Path('/var/tmp'))
        if 'SUDO_UID' in os.environ:
            env['SUDO_UID'] = os.environ['SUDO_UID']
        code = ('import sys; sys.path.insert(0, sys.argv.pop(1)); '
                'import wizard; wizard.entrypoint(snapshot=True)')
        return subprocess.run(['/usr/bin/python3', '-I', '-S', '-B', '-c', code,
                               str(source / 'installer'), *args,
                               '--approved-update-signing-key', str(snapshot_key)],
                              cwd=source, env=env).returncode


INSTALL_PHRASE = 'INSTALL ON FRESH VM'


def confirm_install():
    """Return True for the exact phrase, False for an explicit no; re-ask anything else."""
    while True:
        reply = input(f'Type {INSTALL_PHRASE} to compile and install (or no to cancel): ').strip()
        if reply == INSTALL_PHRASE:
            return True
        if reply.lower() in ('no', 'n', 'cancel'):
            return False
        if reply.upper() == INSTALL_PHRASE:
            print(f'Invalid entry: type the phrase exactly in capital letters: {INSTALL_PHRASE}. Please try again.')
        else:
            print(f'Invalid entry: type {INSTALL_PHRASE} exactly to continue, or no to cancel. Please try again.')


def install(options, https=None, *, admin_password_socket=None, approved_update=None,
            enable_approved_update_timer=False):
    enrollment = None
    assert_fresh()
    if https: tls.preflight(*https)
    if not confirm_install():
        print('Cancelled; nothing installed.'); return
    if approved_update is not None:
        import upgrade_provision as provisioning
        from approved_updates import public_key, valid_sha
        revision, key, fingerprint = approved_update
        if not valid_sha(revision) or not fingerprint:
            raise RuntimeError('Approved updates require the exact full lowercase installed commit and verified publisher fingerprint.')
        pin = public_key(key, expected_fingerprint=fingerprint)
        enrollment = revision, pin
        check_updater_units(provisioning.UNITS)
    for proto in options['protocols']:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((options.get('bind','127.0.0.1'), PORTS[proto]))
    password = None
    if admin_password_socket is not None:
        password = receive_admin_password(admin_password_socket)
    elif sys.stdin.isatty():
        password = choose_admin_password()
    chosen_password = password is not None
    files = generate(**options, admin_password=password)
    del password
    assert_fresh()
    ensure_prerequisites(approved_updates=enrollment is not None)
    if enrollment is not None:
        import upgrade_provision as provisioning
        provisioning.preflight(ROOT)
    if https: tls.ensure_certbot(run)
    created=[]; started=[]
    def file(p,b,mode):
        write_new(p,b,mode); created.append(p)
    def directory(p,mode):
        p.mkdir(mode=mode); created.append(p)
    # Build in a private temporary copy; never use upstream make install.
    with tempfile.TemporaryDirectory(prefix='urf-native-build-') as tmp:
        src=Path(tmp)/'reflector'
        # Prior builds in the checkout may predate its Admin features or use
        # different flags. Never let make reuse those artifacts or dependencies.
        shutil.copytree(ROOT/'source/reflector', src, ignore=shutil.ignore_patterns(
            '*.o', '*.d', 'urfd', 'inicheck', 'dbutil', 'urfd.mk'))
        shutil.copyfile(ROOT/'source/config/urfd.mk',src/'urfd.mk')
        run('/usr/bin/time','-v','make','-C',str(src),'-j1','DHT=false','CRED_SQLITE=false','CRED_MYSQL=false','CRED_PGSQL=false','urfd','inicheck',timeout=7200)
        assert_fresh()
        if https: tls.preflight(*https)
        try:
            directory(DATA,0o700); directory(STATE,0o700)
            for name,body in files.items():
                file((STATE if name=='health-policy.json' else DATA)/name,body,0o600)
            # Quiet validator output can still contain private values; do not print it.
            run(str(src/'inicheck'),'-q',str(DATA/'urfd.ini'),capture_output=True)
            print('[PASS] Native configuration validation')
            for target, source in [(BIN,src/'urfd'),(CHECK,src/'inicheck'),(SUP,ROOT/'supervisor/urf-config-supervisor.py')]: file(target,source.read_bytes(),0o755)
            file(STATE/'activation-engine.py',(ROOT/'supervisor/activation-engine.py').read_bytes(),0o600)
            directory(WEB.parent,0o755); directory(WEB,0o755)
            for item in sorted((ROOT/'source/dashboard').rglob('*')):
                target=WEB/item.relative_to(ROOT/'source/dashboard')
                if item.is_symlink(): raise RuntimeError('Unexpected dashboard symlink')
                if item.is_dir(): directory(target,0o755)
                elif item.is_file(): file(target,item.read_bytes(),0o644)
            file(NGCONF,tls.nginx_config(NGINX,https[0]) if https else NGINX,0o644)
            if https:
                directory(tls.WEBROOT,0o755); tls.WEBROOT.chmod(0o755)
            # Parent umask is private; explicitly set intended public dashboard modes.
            for p in created:
                if p==WEB.parent or p==WEB or WEB in p.parents: p.chmod(0o755 if p.is_dir() else 0o644)
            for p in (BIN,CHECK,SUP): p.chmod(0o755)
            for u,body in zip(UNITS,(REFLECTOR_UNIT,WEB_UNIT,(ROOT/'supervisor/urf-config-supervisor.service').read_text())):
                file(UNITDIR/u,body,0o644); (UNITDIR/u).chmod(0o644)
            NGCONF.chmod(0o644)
            run('/usr/sbin/nginx','-t','-c',str(NGCONF))
            run('systemctl','daemon-reload')
            for u in UNITS:
                started.append(u); run('systemctl','start',u)
            deadline=time.monotonic()+90
            while time.monotonic()<deadline:
                try:
                    h=json.loads((STATE/'health.json').read_text())
                    if h.get('healthy') and not h.get('activation_enabled') and time.time()-h['timestamp']<15: break
                except (OSError,ValueError,KeyError): pass
                time.sleep(1)
            else: raise RuntimeError('Reflector monitor did not report healthy')
            verify_dashboard(WEB)
            if https:
                host,email=https
                tls.issue(host,email,run)
                import maintenance
                maintenance.atomic(NGCONF,tls.nginx_config(NGINX,host,True).encode(),0o644)
                run('/usr/sbin/nginx','-t','-c',str(NGCONF))
                run('systemctl','reload','urf-review-web')
                tls.verify(host)
                tls.HOOK.parent.mkdir(parents=True,exist_ok=True)
                file(tls.HOOK,tls.hook(host),0o755); tls.HOOK.chmod(0o755)
                run('systemctl','enable','--now','certbot.timer')
                print('[PASS] Public HTTPS and renewal hook installed')
            run('systemctl','enable',*UNITS)
            import maintenance
            receipt = maintenance.record(transaction=enrollment is not None)
            created.append(maintenance.MANIFEST)
            print('[PASS] Dashboard and monitor healthy; activation remains disabled')
            if https: print('Public dashboard: https://'+https[0]+'/?show=admin')
            print('Use SSH forwarding: ssh -L 8080:127.0.0.1:8080 USER@SERVER')
            print('Open http://127.0.0.1:8080/?show=admin and sign in as admin.')
            if chosen_password:
                print('Use the Admin password you chose during setup.')
            else:
                print('The generated Admin password is in root-private urfd.ini.')
        except BaseException:
            # Stop only our newly created units. Keep private generated data for investigation.
            for u in reversed(started): subprocess.run(['systemctl','disable','--now',u],timeout=120,check=False)
            for p in reversed(created):
                if p==DATA or DATA in p.parents or p==STATE or STATE in p.parents: continue
                try: p.rmdir() if p.is_dir() else p.unlink()
                except OSError: pass
            subprocess.run(['systemctl','daemon-reload'],check=False)
            print('Installation failed. Newly created configuration/state retained privately for diagnosis; no automatic retry. HTTPS certificates, ACME directories and Certbot timer may remain.',file=sys.stderr)
            raise
    if enrollment is not None:
        try:
            enroll_fresh_updater(*enrollment, receipt=receipt)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError('Reflector was installed, but approved updater setup did not finish cleanly. '
                               'The installer neither started nor enabled the timer. The policy may already exist. '
                               'Do not rerun the fresh installer; use ./setup.sh --approved-update-state. '
                               'Updater diagnostic: ' + str(exc)) from None
        if enable_approved_update_timer:
            start_fresh_updater_timer()
            print('Approved updates enrolled in manual mode and the timer is active. Apply updates from Admin.')
        else:
            print('Approved updates enrolled in manual mode. The timer was not started or enabled.')

def choose_setup_args() -> list[str] | None:
    choices = {
        '1': ('Private install (dashboard and radio on this server only)', ['--install']),
        '2': ('Public HTTPS dashboard only (radio stays private)', ['--install', '--https']),
        '3': ('Public radio only (dashboard stays private)', ['--install', '--public-radio']),
        '4': ('Public HTTPS dashboard and public radio', ['--install', '--https', '--public-radio']),
        '5': ('See the setup questions or save sample files (no installation)', []),
    }
    print('Choose how to set up URFD-NG Enhanced:')
    for number, (description, _) in choices.items():
        print(f'  {number}. {description}')
    print('  0. Exit without changes')
    while True:
        reply = ask('Choose a setup type', '0')
        if reply == '0':
            return None
        if reply in choices:
            return choices[reply][1]
        print(f'Invalid entry: {reply!r} is not a listed setup type. Choose a number from 0 through 5.')


def choose_update_enrollment():
    if not ask_yes_no('Enable signed software updates from Admin?', 'no'):
        return []

    print('Signed updates are checked on a schedule and installed only after you approve them in Admin.')
    from fresh_update_source import current_revision
    revision = current_revision(Path(__file__).resolve().parents[1])
    return [f'--approved-update-installed={revision}',
            f'--approved-update-signing-key={UPDATE_PUBLISHER_KEY}',
            f'--approved-update-fingerprint={UPDATE_PUBLISHER_FINGERPRINT}',
            '--enable-approved-update-timer']


def main(argv: list[str] | None = None, *, snapshot=False):
    p=argparse.ArgumentParser(description=__doc__)
    action = p.add_mutually_exclusive_group()
    action.add_argument('--install',action='store_true',help='install on a fresh Ubuntu VM')
    action.add_argument('--approved-update-state',action='store_true',help='read local enrollment records; no update check')
    action.add_argument('--resume-approved-update',action='store_true',help='resume interrupted fresh updater setup only')
    p.add_argument('--https',action='store_true',help='optional public HTTPS dashboard; requires DNS and certbot for install')
    p.add_argument('--public-radio',action='store_true',help='enable public IPv4 radio listeners; explicit external address required')
    p.add_argument('--mmdvm-default-module',help='startup module for new hotspots, or none (default: D if enabled, otherwise first entered module)')
    p.add_argument('--require-hotspot-passwords',action='store_true',help='require passwords on the incoming MMDVM listener')
    p.add_argument('--approved-update-installed',help='opt in with the exact full commit of this trusted checkout')
    p.add_argument('--approved-update-signing-key',type=Path,help='trusted publisher SSH public key file')
    p.add_argument('--approved-update-fingerprint',help='publisher SSH SHA256 fingerprint verified out of band')
    p.add_argument('--enable-approved-update-timer', action='store_true',
                   help='start and enable the updater timer after successful fresh manual enrollment (default: off)')
    p.add_argument('--output',type=Path,default=Path('private-install-preview'))
    p.add_argument('--admin-password-socket',help=argparse.SUPPRESS)
    args = sys.argv[1:] if argv is None else argv
    interactive_enrollment = False
    if not args and sys.stdin.isatty():
        args = choose_setup_args()
        if args is None:
            print('Cancelled; no changes made.')
            return
        if '--install' in args:
            require_password_terminal()
            enrollment = choose_update_enrollment()
            args += enrollment
            interactive_enrollment = bool(enrollment)
    a=p.parse_args(args)
    policy = (a.approved_update_installed, a.approved_update_signing_key, a.approved_update_fingerprint)
    opt_in = any(value is not None for value in policy)
    if a.enable_approved_update_timer and not (a.install and all(policy)):
        p.error('--enable-approved-update-timer requires --install and all three --approved-update-* inputs.')
    if ((opt_in and (not (a.install or a.resume_approved_update) or not all(policy)))
            or (a.resume_approved_update and not opt_in)):
        p.error('Provide all three --approved-update-* inputs with --install or --resume-approved-update.')
    if a.admin_password_socket is not None and (not a.install or os.geteuid() != 0):
        p.error('Invalid installer handoff; run ./setup.sh without sudo from your login shell.')
    if opt_in and os.geteuid() != 0 and not interactive_enrollment:
        raise RuntimeError('Fresh updater opt-in and recovery need a root login on the native host.')
    if a.install and sys.stdin.isatty() and a.admin_password_socket is None:
        require_password_terminal()
        if os.geteuid() != 0:
            rc = elevate_install(args)
            if rc:
                raise SystemExit(rc if rc > 0 else 128 - rc)
            return
    os.umask(0o077)
    if a.approved_update_state:
        if os.geteuid() != 0:
            raise RuntimeError('Reading approved updater state requires root.')
        from approved_updates import State, Worker
        print(json.dumps(Worker(State(), None, None).enrollment_status(), sort_keys=True))
        return
    if opt_in and not snapshot:
        if a.admin_password_socket is not None:
            import pwd

            uid = admin_handoff_uid(a.admin_password_socket)
            rc = run_approved_snapshot(args, policy[0], policy[1], identity=(uid, pwd.getpwuid(uid).pw_gid))
        else:
            rc = run_approved_snapshot(args, policy[0], policy[1])
        if rc:
            raise SystemExit(rc if rc > 0 else 128 - rc)
        return
    if a.resume_approved_update:
        from approved_updates import public_key
        revision, key, fingerprint = policy
        enroll_fresh_updater(revision, public_key(key, expected_fingerprint=fingerprint), resume=True)
        print('Approved updates enrolled in manual mode. The timer was not started or enabled.')
        return
    print('Prerequisite packages (fresh VM only): '+PKGS)
    if a.install:
        print('Setup installs missing prerequisites through APT after you confirm.')
    if a.install and a.https:
        print('HTTPS dependency: certbot will be installed if missing after you confirm (requires APT access).')
    if a.install: assert_fresh()
    options=collect(a.mmdvm_default_module,a.require_hotspot_passwords)
    https=None
    if a.https:
        host=ask_valid('Public DNS hostname', check_https_host)
        email=ask_valid('Certificate contact email', check_https_email)
        tls.validate(host,email); https=(host,email)
        options['url']='https://'+host+'/'
        print('Public HTTPS dashboard requested.')
    if a.public_radio:
        external = ask_valid('Public IPv4 address', check_public_ipv4)
        options.update(bind='0.0.0.0', external=external)
        generate(**options)
        print('Public UDP ports (allow only selected protocols in your cloud firewall): '+', '.join(str(PORTS[x]) for x in options['protocols']))
    print('Review:',options['callsign'], 'modules='+options['modules'], 'protocols='+','.join(options['protocols']))
    if 'MMDVM' in options['protocols']:
        module = options['mmdvm_default_module']
        print('MMDVM startup module:', 'none (start unlinked)' if module == 'none' else module)
        print('MMDVM hotspot passwords:', 'required' if a.require_hotspot_passwords else 'not required; DMR ID lookup still required')
    print('Public radio listeners requested.' if a.public_radio else 'No public radio listeners.')
    print('No transcoder, directory registration, external bridges or activation.')
    if opt_in:
        print('Approved updater dependencies installed if missing: ' + UPDATER_PKGS)
        print('Approved updates: provision the trusted publisher and enroll manual mode; ' + (
            'enable and start the timer after enrollment.' if a.enable_approved_update_timer else 'leave the timer off.'))
    if a.install:
        install(options, https, admin_password_socket=a.admin_password_socket,
                approved_update=policy if opt_in else None,
                enable_approved_update_timer=a.enable_approved_update_timer)
    else:
        if ask_yes_no('Create private preview files? (yes/no)','no'):
            preview(options,a.output)
            if https:
                write_new(a.output/'nginx-https.conf.example',tls.nginx_config(NGINX,https[0],True))
                write_new(a.output/'renewal-hook.example',tls.hook(https[0]))
        else: print('Cancelled; nothing written.')
def entrypoint(*, snapshot=False):
    try: main(snapshot=snapshot)
    except KeyboardInterrupt:
        print('\nCancelled by operator; setup stopped.', file=sys.stderr); sys.exit(130)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, EOFError) as e:
        print('Stopped:',type(e).__name__,str(e) if isinstance(e,RuntimeError) else 'See private diagnostics / prerequisite checks.',file=sys.stderr); sys.exit(1)


if __name__=='__main__':
    entrypoint()
