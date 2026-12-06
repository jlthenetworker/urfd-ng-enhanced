#!/usr/bin/env python3
"""Radio protocol smoke test against a disposable review reflector (no RF).

Checks, over UDP to --host:
  * M17: two clients link to module A (ACKN); client 1 streams Codec2 frames and
    client 2 receives them with the same source callsign and payload (media relay).
  * M17: link to a module that is not configured is refused (NACK).
  * YSF: poll is answered by the reflector.
  * MMDVM: login with an ID absent from the DMR ID database is refused (MSTNAK).
  * --permissions (root on the reflector host only): live-apply ProtocolsC
    without M17 through the authenticated admin API, verify the M17 link to C is
    refused, restore the exact original value and verify the link is accepted.
It does not prove audio quality, real radio interoperability or DMR voice.
"""
import argparse
import json
import os
import socket
import struct
import sys
import time

ALPHA = ' ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-/.'


def m17_addr(cs):
    v = 0
    for ch in reversed(cs.upper()):
        v = v * 40 + ALPHA.index(ch)
    return v.to_bytes(6, 'big')


def udp(host, port):
    s = socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(3)
    s.connect((host, port))
    return s


def recv_until(s, pred, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            data = s.recv(2048)
        except socket.timeout:
            continue
        if pred(data):
            return data
    return None


def check(cond, label):
    if not cond:
        print('[FAIL]', label, flush=True)
        sys.exit(1)
    print('[PASS]', label, flush=True)


def m17_link(host, port, cs, module):
    s = udp(host, port)
    s.send(b'CONN' + m17_addr(cs) + module.encode())
    r = recv_until(s, lambda d: d[:4] in (b'ACKN', b'NACK'))
    return s, (r[:4].decode() if r else None)


def m17(host, port):
    a, ra = m17_link(host, port, 'N0TST', 'A')
    b, rb = m17_link(host, port, 'N0TSU', 'A')
    check(ra == 'ACKN' and rb == 'ACKN', 'M17 two clients linked to module A')
    sid = 0x4242
    payloads = [bytes([(i * 7 + j) & 0xFF for j in range(16)]) for i in range(12)]
    got = []
    for i, pl in enumerate(payloads):
        fn = i | (0x8000 if i == len(payloads) - 1 else 0)
        lich = b'\xff' * 6  # broadcast destination
        lich += m17_addr('N0TST') + struct.pack('>H', 0x0005) + b'\x00' * 14
        frame = b'M17 ' + struct.pack('>H', sid) + lich + struct.pack('>H', fn) + pl + b'\x00\x00'
        assert len(frame) == 54
        a.send(frame)
        time.sleep(0.04)
        try:
            while True:
                b.settimeout(0.01)
                d = b.recv(2048)
                if d[:4] == b'M17 ' and len(d) == 54:
                    got.append(d)
        except (socket.timeout, BlockingIOError):
            pass
    b.settimeout(1)
    end = time.monotonic() + 2
    while time.monotonic() < end:
        try:
            d = b.recv(2048)
            if d[:4] == b'M17 ' and len(d) == 54:
                got.append(d)
        except socket.timeout:
            break
    srcs = {d[12:18] for d in got}
    relayed = {d[36:52] for d in got}
    check(len(got) >= len(payloads) // 2 and srcs == {m17_addr('N0TST')} and relayed <= set(payloads)
          and len(relayed & set(payloads)) >= len(payloads) // 2,
          f'M17 media relayed client1 -> client2 ({len(got)} frames, payload intact)')
    for s, cs in ((a, 'N0TST'), (b, 'N0TSU')):
        s.send(b'DISC' + m17_addr(cs))
        s.close()
    z, rz = m17_link(host, port, 'N0TST', 'Z')
    z.close()
    check(rz == 'NACK', 'M17 link to unconfigured module Z refused')


def ysf(host, port):
    s = udp(host, port)
    s.send(b'YSFP' + b'N0TST     ')
    r = recv_until(s, lambda d: d.startswith(b'YSFP'))
    s.close()
    check(r is not None and r.startswith(b'YSFPREFLECTOR'), 'YSF poll answered')


def mmdvm(host, port):
    s = udp(host, port)
    s.send(b'RPTL' + struct.pack('>I', 1234567))
    r = recv_until(s, lambda d: d[:6] in (b'MSTNAK', b'RPTACK'))
    s.close()
    check(r is not None and r.startswith(b'MSTNAK'), 'MMDVM unknown/unauthenticated ID refused (MSTNAK)')


def permissions(host, port):
    import importlib.util
    from importlib.machinery import SourceFileLoader
    sys.dont_write_bytecode = True
    src = '/var/lib/urf-config-supervisor/activation-engine.py'
    spec = importlib.util.spec_from_file_location('engine', src, loader=SourceFileLoader('engine', src))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    ini = '/usr/local/etc/urfd-ng/urfd.ini'
    from pathlib import Path
    original = m.private(Path(ini))
    v = m.values(original)

    def api(cmd, **kw):
        def raw(p):
            with socket.create_connection(('127.0.0.1', 10101), timeout=30) as c:
                c.sendall((json.dumps(p) + '\n').encode())
                with c.makefile('rb') as f:
                    return json.loads(f.readline(4 * 1024 * 1024))
        a = raw({'cmd': 'auth', 'user': v[('Admin', 'User')][0], 'password': v[('Admin', 'Password')][0]})
        return raw({'cmd': cmd, 'token': a['token'], **kw})

    def apply(value):
        rev = m.sha(m.private(Path(ini)))
        r = api('general_config_edit', action='apply', revision=rev,
                changes=[{'section': 'Modules', 'key': 'ProtocolsC', 'value': value}])
        check(r.get('status') == 'ok', 'Live apply ProtocolsC=' + value)
        time.sleep(4)
    before = v[('Modules', 'ProtocolsC')][0]
    without = ','.join(p for p in before.split(',') if p.strip() != 'M17')
    apply(without)
    s, r = m17_link(host, port, 'N0TST', 'C')
    s.close()
    check(r == 'NACK', 'M17 refused on module C after live permission removal')
    apply(before)
    s, r = m17_link(host, port, 'N0TST', 'C')
    s.send(b'DISC' + m17_addr('N0TST'))
    s.close()
    check(r == 'ACKN', 'M17 accepted on module C after permission restore')
    check(m.private(Path(ini)) == original, 'INI restored byte-for-byte after live permission test')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--m17', type=int, default=17000)
    p.add_argument('--ysf', type=int, default=42000)
    p.add_argument('--mmdvm', type=int, default=62030)
    p.add_argument('--permissions', action='store_true')
    a = p.parse_args()
    m17(a.host, a.m17)
    ysf(a.host, a.ysf)
    mmdvm(a.host, a.mmdvm)
    if a.permissions:
        if os.geteuid() != 0:
            sys.exit('--permissions requires root on the disposable reflector host')
        permissions(a.host, a.m17)


if __name__ == '__main__':
    main()
