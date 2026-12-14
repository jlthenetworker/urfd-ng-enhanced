"""Disposable HTTPS routing tests: no service manager, public DNS or external sockets."""
import base64
from contextlib import contextmanager
from email.message import Message
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from typing import cast
import unittest
from unittest.mock import patch

INSTALLER = Path(__file__).resolve().parents[1] / 'installer'
HOST = 'reflector.test.invalid'
ROUTES = {'/urf/': b'index\n', '/urf/js/admin.js': b'admin\x00\n',
          '/urf/js/dashboard.js': b'dashboard\n'}


def module():
    sys.path.insert(0, str(INSTALLER))
    try:
        return import_module('upgrade_web_check')
    finally:
        sys.path.pop(0)


class FixtureServer(ThreadingHTTPServer):
    requests: list[tuple[str, Message]]
    sni: list[str | None]
    routes: dict[str, bytes]
    redirect = ''
    ws_status = 101
    ws_upgrade = 'websocket'
    ws_accept_override = ''

    def handle_error(self, request, client_address):
        # Refusing a TLS stream before sending HTTP can make OpenSSL get EPIPE
        # while attempting to send a TLS 1.3 session ticket on this endpoint.
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


class Routes(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        server = cast(FixtureServer, self.server)
        server.requests.append((self.path, self.headers))
        if server.redirect:
            self.send_response(302)
            self.send_header('Location', server.redirect)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if self.path == '/ws':
            key = self.headers['Sec-WebSocket-Key']
            digest = hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode('ascii'),
                                  usedforsecurity=False).digest()
            self.send_response(server.ws_status)
            self.send_header('Connection', 'Upgrade')
            self.send_header('Upgrade', server.ws_upgrade)
            self.send_header('Sec-WebSocket-Accept', server.ws_accept_override or base64.b64encode(digest).decode('ascii'))
            self.end_headers()
            self.close_connection = True
            return
        body = server.routes[self.path]
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory(prefix='upgrade-web-check-')
        cls.addClassCleanup(tmp.cleanup)
        cls.scratch = Path(tmp.name)
        cls.cert = cls.scratch / 'server.pem'
        cls.key = cls.scratch / 'server.key'
        subprocess.run(['/usr/bin/openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-noenc', '-days', '1',
                        '-subj', f'/CN={HOST}', '-addext', f'subjectAltName=DNS:{HOST},IP:127.0.0.1',
                        '-keyout', cls.key, '-out', cls.cert], capture_output=True, check=True, timeout=20)

    @contextmanager
    def fixture(self):
        web = module()
        with FixtureServer(('127.0.0.1', 0), Routes) as server:
            server.requests, server.sni, server.routes = [], [], ROUTES.copy()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.cert, self.key)
            context.set_servername_callback(lambda _sock, name, _ctx: server.sni.append(name))
            server.socket = context.wrap_socket(server.socket, server_side=True)
            port = server.server_address[1]
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
            thread.start()
            try:
                with TemporaryDirectory(dir=self.scratch) as local:
                    root = Path(local)
                    ini = root / 'urfd.ini'
                    origin = f'https://{HOST}:{port}'
                    ini.write_bytes(f'[Names]\nDashboardUrl = {origin}/urf/ # legacy comment\n'.encode())
                    (root / 'js').mkdir()
                    (root / 'index.html').write_bytes(ROUTES['/urf/'])
                    (root / 'js/admin.js').write_bytes(ROUTES['/urf/js/admin.js'])
                    (root / 'js/dashboard.js').write_bytes(ROUTES['/urf/js/dashboard.js'])
                    # Supply the disposable fixture's file/service identities only.
                    # TLS, TCP peer ownership, HTTP and websocket checks remain real.
                    props = {'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running',
                             'MainPID': str(os.getpid()), 'InvocationID': 'a' * 32}
                    with (patch.object(web.legacy, '_ini', return_value=ini),
                          patch.object(web.legacy, 'WEB', root),
                          patch.object(web.legacy, '_unit', return_value=props),
                          patch.object(web.m, 'read_native', side_effect=lambda path, *_: path.read_bytes()),
                          patch.object(web, 'LIGHTTPD_BIN', Path(sys.executable)),
                          patch.object(web, 'CA_BUNDLE', self.cert),
                          patch.object(socket, 'getaddrinfo', side_effect=AssertionError('unexpected DNS'))):
                        yield SimpleNamespace(web=web, ini=ini, origin=origin, server=server, root=root)
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_https_checks_exact_assets_and_same_origin_websocket_without_dns_or_credentials(self):
        with self.fixture() as f:
            self.assertIsNone(f.web.verify())
            self.assertEqual([path for path, _ in f.server.requests], [*ROUTES, '/ws'])
            self.assertEqual(f.server.sni, [HOST] * (len(ROUTES) + 1))
            for _, headers in f.server.requests:
                self.assertEqual(headers['Host'], f.origin.removeprefix('https://'))
                for name in ('Authorization', 'Cookie', 'Proxy-Authorization'):
                    self.assertNotIn(name, headers)
            self.assertEqual(f.server.requests[-1][1]['Origin'], f.origin)
            self.assertEqual(f.server.requests[-1][1]['Sec-WebSocket-Version'], '13')

    def test_pre_and_post_compare_the_bytes_installed_at_each_gate(self):
        with self.fixture() as f:
            f.web.verify()
            updated = b'ADMIN\x00\n'  # Deliberately keep the old length.
            local = f.root / 'js/admin.js'
            local.write_bytes(updated)
            with self.assertRaisesRegex(f.web.Refused, '/urf/js/admin.js') as err:
                f.web.verify()
            self.assertNotIn('ADMIN', str(err.exception))
            f.server.routes['/urf/js/admin.js'] = updated
            before = local.stat()
            f.web.verify()
            after = local.stat()
            self.assertEqual((before.st_ino, before.st_mtime_ns, before.st_ctime_ns),
                             (after.st_ino, after.st_mtime_ns, after.st_ctime_ns))
            self.assertEqual(local.read_bytes(), updated)

    def test_stale_dashboard_transport_cannot_pass_the_routing_check(self):
        with self.fixture() as f:
            (f.root / 'js/dashboard.js').write_bytes(b'new-dashboard')
            f.server.routes['/urf/js/dashboard.js'] = b'old-dashboard'
            with self.assertRaisesRegex(f.web.Refused, '/urf/js/dashboard.js'):
                f.web.verify()

    def test_invalid_websocket_responses_fail_even_with_correct_static_assets(self):
        with self.fixture() as f:
            for setting, invalid in [('ws_status', 200), ('ws_upgrade', 'other'),
                                     ('ws_accept_override', 'incorrect-private-value')]:
                with self.subTest(setting=setting), patch.object(f.server, setting, invalid):
                    with self.assertRaisesRegex(f.web.Refused, 'WebSocket.* /ws') as err:
                        f.web.verify()
                    self.assertNotIn('incorrect-private-value', str(err.exception))

    def test_redirect_is_rejected_not_followed_and_target_is_not_disclosed(self):
        with self.fixture() as f:
            f.server.redirect = 'https://redirect-to-private.invalid/path'
            with self.assertRaisesRegex(f.web.Refused, 'exact installed dashboard bytes at /urf/') as err:
                f.web.verify()
            self.assertNotIn('redirect-to-private.invalid', str(err.exception))
            self.assertEqual([path for path, _ in f.server.requests], ['/urf/'])

    def test_certificate_for_wrong_name_is_rejected(self):
        with self.fixture() as f:
            f.ini.write_text(f'[Names]\nDashboardUrl = {f.origin.replace(HOST, "different.invalid")}/\n')
            with self.assertRaisesRegex(f.web.Refused, 'certificate could not be verified') as err:
                f.web.verify()
            self.assertNotIn('different.invalid', str(err.exception))
            self.assertEqual(f.server.requests, [])

    def test_untrusted_certificate_cannot_be_admitted_via_environment(self):
        with self.fixture() as f:
            keylog = f.root / 'no-keylog'
            with (patch.object(f.web, 'CA_BUNDLE', Path('/etc/ssl/certs/ca-certificates.crt')),
                  patch.dict(os.environ, {'SSL_CERT_FILE': str(self.cert), 'SSLKEYLOGFILE': str(keylog)})):
                with self.assertRaisesRegex(f.web.Refused, 'certificate could not be verified'):
                    f.web.verify()
            self.assertFalse(keylog.exists())
            self.assertEqual(f.server.requests, [])

    def test_trusted_loopback_ip_certificate_is_supported(self):
        with self.fixture() as f:
            origin = f.origin.replace(HOST, '127.0.0.1')
            f.ini.write_text(f'[Names]\nDashboardUrl = {origin}/urf/\n')
            f.web.verify()
            self.assertEqual(f.server.requests[-1][1]['Origin'], origin)

    def test_refuses_unrelated_process_even_when_tls_would_pass(self):
        with self.fixture() as f, subprocess.Popen(['/usr/bin/sleep', '30']) as unrelated:
            try:
                with patch.object(f.web, '_lighttpd_identity', return_value=(unrelated.pid, 'fixture')):
                    with self.assertRaisesRegex(f.web.Refused, 'not owned by the running Lighttpd process'):
                        f.web.verify()
                self.assertEqual(f.server.requests, [])
            finally:
                unrelated.terminate()

    def test_refuses_unit_whose_main_process_is_not_the_expected_executable(self):
        with self.fixture() as f, patch.object(f.web, 'LIGHTTPD_BIN', Path('/usr/bin/sleep')):
            with self.assertRaisesRegex(f.web.Refused, 'not be identified as Lighttpd'):
                f.web.verify()
            self.assertEqual(f.server.sni, [])

    def test_refuses_unsupported_or_ambiguous_ini_origins_without_network(self):
        with self.fixture() as f:
            for value in [f.origin.replace('https:', 'http:'), f.origin + '/other', f.origin + '/?x=private',
                          f.origin + '/#private', f.origin.replace('://', '://user:private@'),
                          f.origin + '\\private', 'https://[::1]/', f.origin + '\nDashboardUrl = ' + f.origin,
                          f.origin + '\n[Names]', f.origin.replace(str(f.server.server_port), '65536')]:
                with self.subTest(value=value):
                    f.ini.write_text(f'[Names]\nDashboardUrl = {value}\n')
                    with self.assertRaisesRegex(f.web.Refused, r'\[Names\] DashboardUrl') as err:
                        f.web.verify()
                    self.assertNotIn('private', str(err.exception))
            self.assertEqual(f.server.sni, [])


if __name__ == '__main__':
    unittest.main()
