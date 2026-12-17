"""Optional public HTTPS dashboard; radio exposure is configured separately."""
import os, re, shutil, socket, subprocess, ssl, urllib.request
from pathlib import Path
WEBROOT=Path('/var/www/urf-review-acme')
HOOK=Path('/etc/letsencrypt/renewal-hooks/deploy/urf-review-web-reload.sh')
CERTROOT=Path('/etc/letsencrypt')
APT_CERTBOT='/usr/bin/certbot'

def validate_host(host):
    if len(host)>253 or not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?',host):
        raise ValueError('Enter a valid public DNS hostname')

def validate_email(email):
    if not re.fullmatch(r'[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}',email) or len(email)>254:
        raise ValueError('Enter a valid certificate contact email')

def validate(host,email):
    validate_host(host)
    validate_email(email)

def ensure_certbot(run):
    # This installer relies on the APT package's certbot.timer and renewal hook layout.
    if shutil.which(APT_CERTBOT) and not os.path.islink(APT_CERTBOT): return
    other_locations=(APT_CERTBOT,'/usr/local/bin/certbot','/snap/bin/certbot','/snap/certbot/current')
    if shutil.which('certbot') or any(os.path.lexists(path) for path in other_locations):
        raise RuntimeError('Found an existing non-APT or unusable Certbot installation. Setup will not install a second copy. '
                           'Use a fresh Ubuntu host or resolve the existing installation before retrying.')
    print("Installing certbot from the system's configured APT repositories...")
    try:
        # The wizard's private umask is for reflector files, not system packages.
        run('/usr/bin/apt-get','update',timeout=300,umask=0o022)
        run('/usr/bin/apt-get','install','-y','certbot',timeout=600,umask=0o022)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('Could not install certbot. Check the APT error above, then rerun setup.') from exc
    if not shutil.which(APT_CERTBOT) or os.path.islink(APT_CERTBOT):
        raise RuntimeError('APT completed, but /usr/bin/certbot is unavailable or not the expected executable.')

def preflight(host,email):
    validate(host,email)
    if not socket.getaddrinfo(host,80,socket.AF_INET,socket.SOCK_STREAM): raise RuntimeError('Public DNS A record required')
    for p in (WEBROOT,HOOK,CERTROOT/'live'/host,CERTROOT/'archive'/host,CERTROOT/'renewal'/(host+'.conf')):
        if os.path.lexists(p): raise RuntimeError('Existing HTTPS path; refusing overwrite: '+str(p))
    for port in (80,443):
        with socket.socket() as s:s.bind(('0.0.0.0',port))

def nginx_config(private,host,tls=False):
    validate(host,'placeholder@example.com')
    if not private.endswith('}\n'): raise ValueError('Unexpected base nginx config')
    http='''    server {
        listen 80;
        server_name HOST;
        location ^~ /.well-known/acme-challenge/ { root /var/www/urf-review-acme; try_files $uri =404; }
        location / { RESPONSE }
    }
'''.replace('HOST',host).replace('RESPONSE','return 301 https://'+host+'$request_uri;' if tls else 'return 404;')
    public=''
    if tls:
        private_server=private[private.index('    server {'):private.rindex('}')]
        public=private_server.replace('listen 127.0.0.1:8080;','listen 443 ssl;').replace('server_name localhost;',f'''server_name {host};
        ssl_certificate /etc/letsencrypt/live/{host}/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/{host}/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;''')
    return private[:-2]+http+public+'}\n'

def hook(host):
    validate(host,'placeholder@example.com')
    return f'''#!/bin/sh
set -eu
[ "${{RENEWED_LINEAGE:-}}" = "/etc/letsencrypt/live/{host}" ] || exit 0
/usr/sbin/nginx -t -c /etc/urf-review-nginx.conf
systemctl reload urf-review-web
'''

def issue(host,email,run):
    validate(host,email)
    run(APT_CERTBOT,'certonly','--non-interactive','--agree-tos','--email',email,'--webroot','-w',str(WEBROOT),'--cert-name',host,'-d',host,timeout=600)

def verify(host):
    # Normal DNS, trust chain and hostname verification; no insecure TLS bypass.
    with urllib.request.urlopen('https://'+host+'/',timeout=15,context=ssl.create_default_context()) as r:
        if r.status!=200 or b'js/admin.js' not in r.read():raise RuntimeError('Public HTTPS dashboard verification failed')
