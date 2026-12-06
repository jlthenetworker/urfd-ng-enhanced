#!/usr/bin/env python3
"""Phase 11D experimental native installer. Default is a private preview only."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from configure import generate, PORTS
import https_setup as tls

ROOT = Path(__file__).resolve().parents[1]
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
# Runs as root because the transaction design requires root-owned private files.
# Confine writes to the configuration directory and drop unneeded kernel access.
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/usr/local/etc/urfd-ng
ProtectHome=true
PrivateTmp=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
RestrictRealtime=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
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
NoNewPrivileges=true
ProtectSystem=full
ProtectHome=true
PrivateTmp=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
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

def collect():
    print('\nURFD-NG Enhanced — private native installation wizard (development)')
    print('No production migration. Radio listeners are private unless --public-radio is selected; dashboard access is private unless --https is selected.')
    while True:
        call = ask('Reflector identity (URF + three letters/digits)').upper()
        modules = ask('Enabled modules A–Z', 'A').upper()
        print('Available protocols: ' + ', '.join(PORTS))
        protocols = tuple(x.strip() for x in ask('Comma-separated protocols', 'M17').split(','))
        try:
            ids = {p.lower()+'_id': int(ask(p+' reflector ID')) for p in ('P25','NXDN') if p in protocols}
            options = dict(callsign=call,url='http://127.0.0.1:8080/',modules=modules,protocols=protocols,**ids)
            # Validate without displaying or persisting any generated credentials.
            generate(**options)
            return options
        except ValueError as exc:
            print('Invalid selection:', exc)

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
    if os.geteuid()!=0: raise RuntimeError('Experimental install requires root')
    osinfo = Path('/etc/os-release').read_text()
    if 'ID=ubuntu\n' not in osinfo and 'ID="ubuntu"\n' not in osinfo: raise RuntimeError('Fresh Ubuntu VM only')
    if not Path('/run/systemd/system').is_dir(): raise RuntimeError('Running systemd required')
    paths = [DATA,STATE,WEB.parent,BIN,CHECK,SUP,NGCONF,Path('/run/urf-review-nginx.pid'),Path('/usr/local/etc/urfd'),Path('/usr/local/bin/urfd'),Path('/usr/local/bin/tcd')]
    paths += [UNITDIR/u for u in UNITS]
    if any(os.path.lexists(p) for p in paths): raise RuntimeError('Existing installation or destination detected; refusing overwrite')
    for unit in (*UNITS,'urfd.service','tcd.service','tcd-ng.service','mrefd.service'):
        result = subprocess.run(['systemctl','show',unit,'-p','LoadState','--value'],capture_output=True,text=True,timeout=10)
        if result.stdout.strip()!='not-found': raise RuntimeError('Existing or uncertain service: '+unit)
    for exe in ('make','g++','pkg-config','ss','systemctl','/usr/sbin/nginx','/usr/bin/time'):
        if not shutil.which(exe): raise RuntimeError('Missing prerequisite: '+exe)
    if not Path('/etc/nginx/mime.types').is_file(): raise RuntimeError('nginx mime.types missing')
    for port in (8080,10101,10102):
        with socket.socket() as sock: sock.bind(('127.0.0.1',port))

def install(options, https=None):
    assert_fresh()
    if https: tls.preflight(*https)
    if input('Type INSTALL ON FRESH VM to compile and install: ').strip()!='INSTALL ON FRESH VM':
        print('Cancelled; nothing installed.'); return
    files = generate(**options)
    for proto in options['protocols']:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((options.get('bind','127.0.0.1'), PORTS[proto]))
    created=[]; started=[]
    def file(p,b,mode):
        write_new(p,b,mode); created.append(p)
    def directory(p,mode):
        p.mkdir(mode=mode); created.append(p)
    # Build in a private temporary copy; never use upstream make install.
    with tempfile.TemporaryDirectory(prefix='urf-native-build-') as tmp:
        src=Path(tmp)/'reflector'; shutil.copytree(ROOT/'source/reflector',src)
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
            import urllib.request
            with urllib.request.urlopen('http://127.0.0.1:8080/',timeout=5) as r:
                if r.status!=200 or b'js/admin.js' not in r.read(): raise RuntimeError('Dashboard HTTP check failed')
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
            maintenance.record()
            created.append(maintenance.MANIFEST)
            print('[PASS] Dashboard and monitor healthy; activation remains disabled')
            if https: print('Public dashboard: https://'+https[0]+'/?show=admin')
            print('Use SSH forwarding: ssh -L 8080:127.0.0.1:8080 USER@SERVER')
            print('Open http://127.0.0.1:8080/?show=admin; admin password is in root-private urfd.ini.')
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

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--install',action='store_true',help='experimental install on disposable Ubuntu VM only')
    p.add_argument('--https',action='store_true',help='optional public HTTPS dashboard; requires DNS and certbot for install')
    p.add_argument('--public-radio',action='store_true',help='experimental public IPv4 radio listeners; explicit external address required')
    p.add_argument('--output',type=Path,default=Path('private-install-preview'))
    a=p.parse_args(); os.umask(0o077)
    print('Prerequisite packages (fresh VM only): '+PKGS)
    if a.install: assert_fresh()
    options=collect()
    https=None
    if a.https:
        host=ask('Public DNS hostname').lower(); email=ask('Certificate contact email')
        tls.validate(host,email); https=(host,email)
        options['url']='https://'+host+'/'
        print('Public HTTPS dashboard requested.')
    if a.public_radio:
        external = ipaddress.IPv4Address(ask('Public IPv4 address'))
        if not external.is_global or external.is_multicast:
            raise ValueError('A globally routable unicast IPv4 address is required')
        options.update(bind='0.0.0.0', external=str(external))
        generate(**options)
        print('Public UDP ports (allow only selected protocols in your cloud firewall): '+', '.join(str(PORTS[x]) for x in options['protocols']))
        print('MMDVM authentication remains required; configure individual users before connecting DMR hotspots.')
    print('Review:',options['callsign'], 'modules='+options['modules'], 'protocols='+','.join(options['protocols']))
    print('Public radio listeners requested.' if a.public_radio else 'No public radio listeners.')
    print('No transcoder, directory registration, external bridges or activation.')
    if a.install: install(options,https)
    else:
        if ask('Create private preview files? (yes/no)','no').lower()=='yes':
            preview(options,a.output)
            if https:
                write_new(a.output/'nginx-https.conf.example',tls.nginx_config(NGINX,https[0],True))
                write_new(a.output/'renewal-hook.example',tls.hook(https[0]))
        else: print('Cancelled; nothing written.')
if __name__=='__main__':
    try: main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, EOFError) as e:
        print('Stopped:',type(e).__name__,str(e) if isinstance(e,RuntimeError) else 'See private diagnostics / prerequisite checks.',file=sys.stderr); sys.exit(1)
