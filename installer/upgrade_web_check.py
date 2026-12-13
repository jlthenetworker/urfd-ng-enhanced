"""Read-only routing check for the supported existing Lighttpd installation.

Checks the configured HTTPS virtual host from this machine over IPv4 loopback,
not public DNS, a CDN or an external listener. The running Lighttpd main
process must own the accepted TCP connections. TLS must validate against the
system CA bundle. This checks the page, both scripts and the WebSocket handshake,
not browser behavior, credentials, or access from outside this machine.
"""
import base64
from contextlib import closing
import hashlib
import http.client
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess

import approved_update_lighttpd as legacy
import maintenance as m

CA_BUNDLE = Path('/etc/ssl/certs/ca-certificates.crt')
LIGHTTPD_BIN = Path('/usr/sbin/lighttpd')
LOOPBACK = '127.0.0.1'
TIMEOUT = 5
MAX_INI = 1024 * 1024
ROUTES = (('/urf/', 'index.html'), ('/urf/js/admin.js', 'js/admin.js'),
          ('/urf/js/dashboard.js', 'js/dashboard.js'))
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
LABEL = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
DASHBOARD_URL = re.compile(rf'https://({LABEL}(?:\.{LABEL})*)(?::([1-9][0-9]{{0,4}}))?(?:/|/urf/?)?')
MAX_URL = len('https://') + 253 + len(':65535/urf/')


class Refused(RuntimeError):
    """Operator-facing refusal; never contains configuration or response values."""


def _origin(data):
    # Match the reflector's case-sensitive keys, first '=', '#' comments and
    # LF lines. Refuse ambiguous Names sections or duplicate DashboardUrl keys.
    section = b''
    names = 0
    url = None
    for row in data.split(b'\n'):
        line = row.strip()
        if not line or line.startswith((b'#', b';')):
            continue
        if line.startswith(b'['):
            section, close, _ = line[1:].partition(b']')
            if section == b'Names':
                names += 1
                if not close:
                    break
            continue
        key, equals, value = line.partition(b'=')
        if section == b'Names' and equals and key.rstrip() == b'DashboardUrl':
            if url is not None:
                break
            address, comment, _ = value.lstrip().partition(b'#')
            url = address.rstrip()
            # A URL fragment is not an INI comment we recognize as unambiguous.
            if comment and url == address:
                break
    else:
        if names == 1 and url and len(url) <= MAX_URL and url.isascii():
            match = DASHBOARD_URL.fullmatch(url.decode('ascii'))
            if match:
                host, port_text = match.groups()
                port = int(port_text or '443')
                if len(host) <= 253 and port <= 65535:
                    return host.lower(), port
    raise Refused('A single HTTPS dashboard address is required in the existing [Names] DashboardUrl setting.')


def _lighttpd_identity():
    props = legacy._unit('lighttpd.service', 'InvocationID')
    pid = legacy._running(props)
    if not os.path.samefile(legacy.PROC / str(pid) / 'exe', LIGHTTPD_BIN):
        raise Refused('The running web service could not be identified as Lighttpd.')
    return pid, legacy._invocation(props)


def _proc_address(endpoint, ipv6):
    ip, port = endpoint
    address = (socket.inet_pton(socket.AF_INET6, '::ffff:' + ip) if ipv6 else
               socket.inet_pton(socket.AF_INET, ip))
    return ''.join(f'{word:08X}' for (word,) in struct.iter_unpack('=I', address)) + f':{port:04X}'


def _owned_by_lighttpd(sock, pid):
    # Match the accepted (server-side) TCP tuple and its socket inode, not a
    # Server header or the mere presence of a Lighttpd unit elsewhere on the host.
    proc = legacy.PROC / str(pid)
    server, client = sock.getpeername(), sock.getsockname()
    inodes = set()
    for table in ('tcp', 'tcp6'):
        ipv6 = table == 'tcp6'
        local, peer = _proc_address(server, ipv6), _proc_address(client, ipv6)
        try:
            with (proc / 'net' / table).open(encoding='ascii') as stream:
                next(stream, None)  # header
                for row in stream:
                    fields = row.split()
                    if len(fields) > 9 and fields[1:4] == [local, peer, '01'] and fields[9] != '0':
                        inodes.add(f'socket:[{fields[9]}]')
        except FileNotFoundError:
            if not ipv6:
                raise
    if inodes:
        for fd in (proc / 'fd').iterdir():
            try:
                if os.readlink(fd) in inodes:
                    return
            except FileNotFoundError:
                continue  # An unrelated connection can close during inspection.
    raise Refused('The local HTTPS connection was not owned by the running Lighttpd process.')


class _LoopbackHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, tls, pid):
        super().__init__(host, port, timeout=TIMEOUT, context=tls)
        self._tls = tls
        self._lighttpd_pid = pid

    def connect(self):
        # The configured DNS name is only used for TLS identity/SNI and Host.
        # No resolver, proxy, caller URL or HTTP redirect controls the peer.
        raw = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            raw.settimeout(TIMEOUT)
            raw.connect((LOOPBACK, self.port))
            self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)
            _owned_by_lighttpd(self.sock, self._lighttpd_pid)
        finally:
            raw.close()  # wrap_socket transfers ownership on success.


def _static(client, route, expected):
    client.request('GET', route, headers={'Connection': 'close', 'Cache-Control': 'no-cache'})
    with client.getresponse() as response:
        lengths = response.headers.get_all('Content-Length') or []
        encoding = response.headers.get_all('Content-Encoding') or []
        transfer = response.headers.get_all('Transfer-Encoding') or []
        if (response.status != 200 or encoding not in ([], ['identity'])
                or transfer not in ([], ['chunked']) or (lengths and transfer)
                or (lengths and lengths != [str(len(expected))])
                or response.read(len(expected) + 1) != expected):
            raise Refused(f'Lighttpd did not serve the exact installed dashboard bytes at {route}.')


def _websocket(client, origin):
    key = base64.b64encode(os.urandom(16)).decode('ascii')
    digest = hashlib.sha1((key + WS_GUID).encode('ascii'), usedforsecurity=False).digest()
    accept = base64.b64encode(digest).decode('ascii')
    client.request('GET', '/ws', headers={'Origin': origin, 'Connection': 'Upgrade',
                                         'Upgrade': 'websocket', 'Sec-WebSocket-Version': '13',
                                         'Sec-WebSocket-Key': key})
    with client.getresponse() as response:
        connection = {token.strip().lower() for token in response.getheader('Connection', '').split(',')}
        upgrade = response.headers.get_all('Upgrade') or []
        if (response.version != 11 or response.status != 101 or 'upgrade' not in connection
                or [value.lower() for value in upgrade] != ['websocket']
                or response.headers.get_all('Sec-WebSocket-Accept') != [accept]
                or 'Sec-WebSocket-Protocol' in response.headers or 'Sec-WebSocket-Extensions' in response.headers):
            raise Refused('The reflector WebSocket upgrade did not succeed through Lighttpd at /ws.')


def verify() -> None:
    """Raise Refused if the locally served dashboard or WebSocket is unverified."""
    try:
        ini_path = legacy._ini()
        ini = m.read_native(ini_path, 0o600, MAX_INI)
        host, port = _origin(ini)
        origin = 'https://' + (host if port == 443 else f'{host}:{port}')
        assets = {route: m.read_native(legacy.WEB / name, 0o644, legacy.MAX_ASSET) for route, name in ROUTES}
        identity = _lighttpd_identity()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.hostname_checks_common_name = False
        tls.load_verify_locations(cafile=str(CA_BUNDLE))
        for route, expected in assets.items():
            with closing(_LoopbackHTTPS(host, port, tls, identity[0])) as client:
                _static(client, route, expected)
        with closing(_LoopbackHTTPS(host, port, tls, identity[0])) as client:
            _websocket(client, origin)
        if (_lighttpd_identity() != identity or m.read_native(ini_path, 0o600, MAX_INI) != ini
                or any(m.read_native(legacy.WEB / name, 0o644, legacy.MAX_ASSET) != assets[route]
                       for route, name in ROUTES)):
            raise Refused('Lighttpd, the reflector settings or the dashboard files changed during the routing check.')
    except Refused:
        raise
    except ssl.SSLCertVerificationError:
        raise Refused('The local Lighttpd HTTPS certificate could not be verified for the configured dashboard address.') from None
    except (OSError, RuntimeError, ValueError, http.client.HTTPException, subprocess.SubprocessError):
        raise Refused('Could not verify the local Lighttpd HTTPS routes. Check that the existing dashboard works over local HTTPS.') from None
