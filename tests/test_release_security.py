"""Local security regressions; no real reflector or public connections."""
import http.client
import importlib.util
import json
import os
import pathlib
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
import wizard
import https_setup
from configure import generate


class SecurityTests(unittest.TestCase):
    def test_activation_is_explicitly_off(self):
        data = generate('URF999', 'http://127.0.0.1:8080/')
        self.assertIs(json.loads(data['health-policy.json'])['activation_allowed'], False)
        source = (ROOT / 'source/reflector/BMConfigManager.cpp').read_text()
        # Built in but off by default: the C++ request path needs BOTH the
        # root-private marker and activation_allowed=true in the root-private policy.
        gate = source.split('json BMGeneralActivation(', 1)[1].split('const auto action=', 1)[0]
        self.assertIn('".activation-enabled"', gate)
        self.assertIn('"/var/lib/urf-config-supervisor/health-policy.json"', gate)
        self.assertIn('policy["activation_allowed"]!=true', gate)
        self.assertNotIn('ACTIVATION_TEST_GATE', source + (ROOT / 'source/reflector/Makefile').read_text())
        self.assertNotIn('.activation-enabled', ''.join(generate('URF999', 'http://127.0.0.1:8080/').values()))
        for path in ('installer/wizard.py', 'installer/configure.py', 'installer/maintenance.py'):
            text = (ROOT / path).read_text()
            self.assertNotIn("b'production-v1", text, path)
            self.assertNotIn("'activation_allowed':True", text.replace(' ', ''), path)

    def test_bridge_requires_explicit_password(self):
        # Source-level contract, not a compiled API test.
        source = (ROOT / 'source/reflector/BMConfigManager.cpp').read_text()
        self.assertNotIn('Password = passw0rd', source)
        self.assertIn('cmd["bridge_password"].is_string()', source)
        self.assertIn("c != '#' && c != ';'", source)
        self.assertIn('"Password = " << bridgePassword', source)
        js = (ROOT / 'source/dashboard/js/admin.js').read_text()
        self.assertIn('data.bridge_password = secret;', js)
        self.assertRegex(js, r'type=\\"password\\"[^\n]*id=\\"bm-edit-password\\"')
        self.assertIn("setVal('bm-edit-password', '');", js)
        self.assertIn('dup2(nullfd, STDERR_FILENO)', source)

    def test_proxy_does_not_trust_incoming_forwarding_header(self):
        config = https_setup.nginx_config(wizard.NGINX, 'reflector.example.com', True)
        self.assertEqual(config.count('proxy_set_header X-Forwarded-For $remote_addr;'), 2)
        self.assertEqual(config.count('if ($http_origin != "$scheme://$http_host")'), 2)
        self.assertNotIn('$proxy_add_x_forwarded_for', config)
        self.assertIn('Cache-Control "no-store"', config)

    def test_gitignore_protects_generated_state(self):
        ignore = (ROOT / '.gitignore').read_text()
        for item in ('*.ini', '*.ini.*', '*.pem', '*.key', '**/private-install-preview/', '**/health-policy.json', '**/install-manifest.json'):
            self.assertIn(item, ignore)


@unittest.skipUnless(shutil.which('nginx') and shutil.which('openssl') and pathlib.Path('/etc/nginx/mime.types').is_file(), 'nginx and openssl required for real local proxy test')
class ProxyIntegrationTests(unittest.TestCase):
    def test_private_and_tls_proxy_headers_and_origin(self):
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_GET(self):
                body = json.dumps({'xff': self.headers.get('X-Forwarded-For'), 'origin': self.headers.get('Origin')}).encode()
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        worker = threading.Thread(target=server.serve_forever, daemon=True); worker.start()
        try:
            with tempfile.TemporaryDirectory() as name:
                root = pathlib.Path(name)
                # The disposable nginx process binds only loopback/high ports.
                sockets = [socket.socket() for _ in range(3)]
                try:
                    for s in sockets: s.bind(('127.0.0.1', 0))
                    private, http_port, https = [s.getsockname()[1] for s in sockets]
                finally:
                    for s in sockets: s.close()
                key, cert = root / 'key.pem', root / 'cert.pem'
                subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1','-keyout',str(key),'-out',str(cert)], check=True, stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20)
                cfg = https_setup.nginx_config(wizard.NGINX, 'reflector.example.com', True)
                for old,new in {
                    '/run/urf-review-nginx.pid':str(root/'nginx.pid'),
                    'listen 127.0.0.1:8080;':f'listen 127.0.0.1:{private};',
                    'listen 80;':f'listen 127.0.0.1:{http_port};',
                    'listen 443 ssl;':f'listen 127.0.0.1:{https} ssl;',
                    'http://127.0.0.1:10102':f'http://127.0.0.1:{server.server_port}',
                    '/etc/letsencrypt/live/reflector.example.com/fullchain.pem':str(cert),
                    '/etc/letsencrypt/live/reflector.example.com/privkey.pem':str(key),
                    '/usr/local/share/urfd-ng/dashboard':str(root),
                    '/var/www/urf-review-acme':str(root),
                    'user www-data;':'',
                }.items():cfg=cfg.replace(old,new)
                conf = root/'nginx.conf'; conf.write_text(cfg)
                subprocess.run(['nginx','-t','-p',name,'-c',str(conf)],check=True,capture_output=True,timeout=10)
                proc = subprocess.Popen(['nginx','-p',name,'-c',str(conf),'-g','daemon off; master_process off;'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    end=time.monotonic()+5
                    while True:
                        if proc.poll() is not None: self.fail('Disposable nginx stopped')
                        try:
                            with socket.create_connection(('127.0.0.1',private),timeout=.2): break
                        except OSError:
                            if time.monotonic()>end: self.fail('Disposable nginx did not bind')
                            time.sleep(.05)
                    def request(port,path,origin=None,secure=False):
                        host=f'127.0.0.1:{port}'
                        headers={'Host':host,'X-Forwarded-For':'198.51.100.23'}
                        if origin is not None:headers['Origin']=origin
                        con=http.client.HTTPSConnection('127.0.0.1',port,context=ssl.create_default_context(cafile=str(cert)),timeout=5) if secure else http.client.HTTPConnection('127.0.0.1',port,timeout=5)
                        try:
                            con.request('GET',path,headers=headers);r=con.getresponse();return r.status, r.read(),dict(r.getheaders())
                        finally:con.close()
                    for port,scheme,secure in ((private,'http',False),(https,'https',True)):
                        status,body,_=request(port,'/ws',f'{scheme}://127.0.0.1:{port}',secure)
                        self.assertEqual(status,200); self.assertEqual(json.loads(body)['xff'],'127.0.0.1')
                        self.assertEqual(request(port,'/ws','https://unrelated.example.com',secure)[0],403)
                        self.assertEqual(request(port,'/ws',None,secure)[0],403)
                    status,_,headers=request(http_port,'/')
                    self.assertEqual(status,301);self.assertEqual(headers['Location'],'https://reflector.example.com/')
                finally:
                    proc.terminate()
                    try:proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=5)
        finally:
            server.shutdown();server.server_close();worker.join(timeout=5)

if __name__=='__main__':unittest.main(verbosity=2)
