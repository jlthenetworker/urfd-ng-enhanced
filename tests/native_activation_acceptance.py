#!/usr/bin/env python3
"""Native activation acceptance. Run ONLY on a disposable loopback review installation.

Phases (each prints [PASS] lines; any failure raises and exits non-zero):
  1. Synchronous engine with the background supervisor stopped: native C++
     validate/stage, A-Z membership add/remove, successful M17 port change and
     reversal, occupied-port rejection, injected health-failure rollback,
     injected interruption + journal recovery, stale-draft rejection and
     transaction-lock contention.
  2. Background supervisor systemd service (real sandbox) executing queued
     port activation and reversal.
  3. Optional (URF_ACTIVATION_TEST_BINARY=<path to ACTIVATION_TEST_GATE build>):
     authenticated C++ review/confirm/queue API end to end, including wrong
     confirmation, duplicate request, and membership add/remove. The original
     installed binary is restored byte-for-byte afterwards.
"""
import fcntl
import importlib.util
import json
import os
import socket
import string
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

sys.dont_write_bytecode = True
INI = Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE = Path('/var/lib/urf-config-supervisor')
BIN = Path('/usr/local/bin/urfd-ng')


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path), loader=SourceFileLoader(name, str(path)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def require(value, message):
    if not value:
        raise RuntimeError(message)


def ok(label):
    print('[PASS]', label, flush=True)


def disposable():
    """GitHub-hosted runner, or an explicitly acknowledged disposable container."""
    if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted':
        return True
    if os.environ.get('URF_DISPOSABLE_CONTAINER') != 'DESTROY-AFTER-TEST':
        return False
    virt = subprocess.run(['systemd-detect-virt', '--container'], capture_output=True, text=True, timeout=10)
    return virt.returncode == 0 and virt.stdout.strip() in ('lxc', 'systemd-nspawn', 'docker', 'podman')


def main():
    require(os.geteuid() == 0 and disposable(),
            'Disposable GitHub-hosted runner or acknowledged disposable container only')
    m = load('engine', STATE / 'activation-engine.py')
    runner = load('runner', '/usr/local/sbin/urf-config-supervisor')
    original = m.private(INI)
    original_bin = BIN.read_bytes()
    policy_path = STATE / 'health-policy.json'
    original_policy = m.private(policy_path)
    policy = json.loads(original_policy)
    v = m.values(original)
    require(v.get(('Names', 'Callsign')) == ['URF999'] and
            v.get(('IP Addresses', 'IPv4Binding')) == ['127.0.0.1'] and
            v.get(('Modules', 'Modules')) == ['ABC'] and
            policy.get('activation_allowed') is False, 'Unexpected test installation')
    test_bin = os.environ.get('URF_ACTIVATION_TEST_BINARY')

    def path(s):
        return Path(str(INI) + s)
    marker = path('.activation-enabled')
    draft = path('.general-draft.json')
    queue = path('.activation-request.json')
    journal = path('.activation-transaction.json')
    history = path('.activation-history.json')
    require(not any(os.path.lexists(p) for p in (marker, draft, queue, journal, history)),
            'Unexpected existing transaction state')

    def svc(*args):
        subprocess.run(['systemctl', *args], check=True, timeout=120)

    def raw(payload):
        with socket.create_connection(('127.0.0.1', 10101), timeout=30) as sock:
            sock.sendall((json.dumps(payload) + '\n').encode())
            with sock.makefile('rb') as f:
                return json.loads(f.readline(4 * 1024 * 1024))

    def api(command, **kw):
        current = m.values(m.private(INI))
        auth = raw({'cmd': 'auth', 'user': current[('Admin', 'User')][0],
                    'password': current[('Admin', 'Password')][0]})
        require(auth.get('status') == 'ok' and auth.get('token'), 'Admin authentication failed')
        return raw({'cmd': command, 'token': auth['token'], **kw})

    def wait_api():
        def ready():
            try:
                return api('status').get('status') == 'ok'
            except (OSError, ValueError, RuntimeError):
                return False
        m.wait(ready, 120)

    def stage(section, key, value, queue_it=True):
        rev = m.sha(m.private(INI))
        changes = [{'section': section, 'key': key, 'value': value}]
        for action in ('validate', 'stage'):
            response = api('general_config_edit', action=action, revision=rev, changes=changes)
            require(response.get('status') == 'ok', 'Native ' + action + ' failed: ' + str(response.get('message', '')))
        require(m.sha(m.private(INI)) == rev, 'Stage changed active INI')
        d = json.loads(m.private(draft))
        require(isinstance(d.get('candidate_revision'), str) and len(d['candidate_revision']) == 64,
                'Native draft lacks candidate revision')
        if queue_it:
            m.dump(queue, {'revision': rev, 'draft_revision': m.sha(m.private(draft))})
        return rev

    def history_len():
        return len(json.loads(m.private(history))) if history.exists() else 0

    def result(expected):
        require(not queue.exists() and not journal.exists(), 'Transaction did not finish')
        last = json.loads(m.private(history))[-1]['result']
        require(last == expected, 'Unexpected transaction result: ' + last + ' (expected ' + expected + ')')
        require(runner.verify_admin(m, m.private(INI), policy), 'Authenticated runtime mismatch')

    def run_engine(factory=None):
        e = m.Engine(INI, STATE, factory or runner.VerifiedService(m, policy))
        try:
            e.activate()
        finally:
            e.close()

    def free_port():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(('127.0.0.1', 0))
            return s.getsockname()[1]

    def udp_listening(port, pid):
        return any(f':{port} ' in l and f'pid={pid},' in l for l in m.out('ss', '-H', '-lunp').splitlines())

    def wait_background(before, expected, timeout=240):
        m.wait(lambda: history_len() > before and not queue.exists() and not journal.exists(), timeout)
        result(expected)

    def health_file():
        try:
            return json.loads((STATE / 'health.json').read_text())
        except (OSError, ValueError):
            return {}

    original_port = str(m.portof(original))
    swapped = False
    svc('stop', 'urf-config-supervisor.service')
    try:
        policy['activation_allowed'] = True
        m.dump(policy_path, policy)
        m.atomic(marker, b'production-v1\n')
        require(api('general_config_activation', action='status').get('status') != 'ok',
                'Distribution request gate unexpectedly open in installed build')
        ok('Installed build keeps C++ activation request gate closed')

        # ---- Phase 1: synchronous engine, real systemd stop/start ----
        initial_pid = m.pid()
        stage('Modules', 'Modules', string.ascii_uppercase)
        run_engine()
        result('ACTIVATED')
        require(m.pid() != initial_pid and len(m.expected_modules(m.private(INI))) == 26, 'All-module restart not verified')
        ok('Native C++ stage and supervisor activation of all 26 modules')
        stage('Modules', 'Modules', 'ABC')
        run_engine()
        result('ACTIVATED')
        require(m.private(INI) == original, 'Module removal failed to restore exact baseline')
        ok('Native removal restores exact baseline; authenticated permissions verified')

        target = free_port()
        before_pid = m.pid()
        stage('M17', 'Port', str(target))
        run_engine()
        result('ACTIVATED')
        now_pid = m.pid()
        require(now_pid != before_pid and m.portof(m.private(INI)) == target and udp_listening(target, now_pid)
                and not udp_listening(int(original_port), now_pid) and not draft.exists(),
                'M17 port activation not verified')
        stage('M17', 'Port', original_port)
        run_engine()
        result('ACTIVATED')
        require(m.private(INI) == original and udp_listening(int(original_port), m.pid()), 'M17 port reversal mismatch')
        ok('Successful M17 port activation (new UDP listener) and exact reversal')

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
            occupied.bind(('127.0.0.1', 0))
            target = occupied.getsockname()[1]
            stage('M17', 'Port', str(target))
            old_pid = m.pid()
            run_engine()
            result('REJECTED')
            require(m.pid() == old_pid and m.private(INI) == original and draft.exists(), 'Occupied port changed service')
        ok('Occupied port rejected without restart')

        target = free_port()
        stage('M17', 'Port', str(target))

        class FailOnce(runner.VerifiedService):
            failed = False

            def ready(self, b):
                super().ready(b)
                if not self.failed:
                    self.failed = True
                    raise RuntimeError('Injected post-start health failure')
        run_engine(FailOnce(m, policy))
        result('ROLLED BACK')
        require(m.private(INI) == original and draft.exists(), 'Rollback did not restore exact INI')
        ok('Real stop/start with injected health failure and exact rollback')

        stage('M17', 'Port', str(target))

        class InterruptOnce(runner.VerifiedService):
            def start(self):
                super().start()
                raise KeyboardInterrupt()
        try:
            run_engine(InterruptOnce(m, policy))
        except KeyboardInterrupt:
            pass
        else:
            raise RuntimeError('Interruption injection did not occur')
        require(journal.exists(), 'Durable journal missing')
        wait_api()  # start() returned before the admin socket is listening
        busy = api('general_config_edit', action='validate', revision=m.sha(m.private(INI)),
                   changes=[{'section': 'M17', 'key': 'Port', 'value': original_port}])
        require(busy.get('code') == 'activation_busy', 'Mutation accepted while recovery journal pending')
        e = m.Engine(INI, STATE, runner.VerifiedService(m, policy))
        try:
            e.recover()
        finally:
            e.close()
        result('ROLLED BACK')
        require(m.private(INI) == original, 'Interrupted activation recovery mismatch')
        ok('Real restart interruption, mutation refusal while journal pending, journal recovery')

        # Concurrency: a queued request blocks every native mutation.
        stage('M17', 'Port', str(target))
        busy = api('general_config_edit', action='discard', revision=m.sha(m.private(INI)))
        require(busy.get('code') == 'activation_busy' and draft.exists(), 'Mutation accepted while activation queued')
        # Draft replaced after queueing -> stale request rejected without restart.
        d = json.loads(m.private(draft))
        d['changes'][0]['value'] = str(free_port())
        m.dump(draft, d)
        old_pid = m.pid()
        run_engine()
        result('REJECTED')
        require(m.pid() == old_pid and m.private(INI) == original, 'Stale draft changed service')
        # A held transaction lock blocks both the API and a second engine.
        fd = os.open(str(INI) + '.transaction.lock', os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = api('general_config_edit', action='discard', revision=m.sha(m.private(INI)))
            require(busy.get('code') == 'activation_busy', 'API ignored held transaction lock')
            m.remove(draft)
            m.dump(draft, {'revision': m.sha(original), 'restart_required': True, 'changes': []})
            m.dump(queue, {'revision': m.sha(original), 'draft_revision': m.sha(m.private(draft))})
            blocked = False
            try:
                run_engine()
            except BlockingIOError:
                blocked = True
            require(blocked and queue.exists() and m.private(INI) == original, 'Engine ignored held transaction lock')
        finally:
            os.close(fd)
        m.remove(queue)
        m.remove(draft)
        stale = api('general_config_edit', action='validate', revision='0' * 64,
                    changes=[{'section': 'M17', 'key': 'Port', 'value': str(free_port())}])
        require(stale.get('status') != 'ok', 'Stale revision accepted')
        ok('Concurrent mutation refusal: queued request, held lock, stale draft and stale revision')

        # ---- Phase 2: background supervisor under its systemd sandbox ----
        svc('start', 'urf-config-supervisor.service')
        m.wait(lambda: health_file().get('activation_enabled') is True and health_file().get('healthy') is True, 60)
        target = free_port()
        n = history_len()
        stage('M17', 'Port', str(target))
        wait_background(n, 'ACTIVATED')
        require(m.portof(m.private(INI)) == target and udp_listening(target, m.pid()), 'Background activation mismatch')
        n = history_len()
        stage('M17', 'Port', original_port)
        wait_background(n, 'ACTIVATED')
        require(m.private(INI) == original, 'Background reversal mismatch')
        ok('Background supervisor service (systemd sandbox) activated and reversed M17 port')

        # ---- Phase 3: authenticated C++ review/confirm API (test-gate build) ----
        if test_bin:
            svc('stop', 'urf-config-supervisor.service')
            svc('stop', 'urfd-ng.service')
            m.atomic(BIN, Path(test_bin).read_bytes())
            BIN.chmod(0o755)
            swapped = True
            svc('start', 'urfd-ng.service')
            wait_api()
            svc('start', 'urf-config-supervisor.service')
            require(api('general_config_activation', action='status').get('status') == 'ok', 'Test gate build not open')

            def via_api(section, key, value, expected='ACTIVATED'):
                stage(section, key, value, queue_it=False)
                review = api('general_config_activation', action='review')
                require(review.get('status') == 'ok' and review.get('revision') == m.sha(m.private(INI))
                        and review.get('draft_revision') == m.sha(m.private(draft)), 'Review mismatch')
                bad = api('general_config_activation', action='activate', revision=review['revision'],
                          draft_revision=review['draft_revision'], confirmation='restart')
                require(bad.get('status') != 'ok' and not queue.exists(), 'Unconfirmed activation queued')
                n = history_len()
                good = api('general_config_activation', action='activate', revision=review['revision'],
                           draft_revision=review['draft_revision'], confirmation='RESTART')
                require(good.get('status') == 'ok', 'Confirmed activation refused: ' + str(good.get('message', '')))
                dup = api('general_config_activation', action='activate', revision=review['revision'],
                          draft_revision=review['draft_revision'], confirmation='RESTART')
                require(dup.get('status') != 'ok', 'Duplicate activation accepted')
                wait_background(n, expected)
                st = api('general_config_activation', action='status')
                require(st.get('status') == 'ok' and st['history'][-1]['result'] == expected, 'Status history mismatch')
            target = free_port()
            via_api('M17', 'Port', str(target))
            require(m.portof(m.private(INI)) == target, 'API port activation mismatch')
            via_api('M17', 'Port', original_port)
            via_api('Modules', 'Modules', 'ABCD')
            require(set(m.expected_modules(m.private(INI))) == set('ABCD'), 'API membership add mismatch')
            via_api('Modules', 'Modules', 'ABC')
            require(m.private(INI) == original, 'API membership removal mismatch')
            ok('Authenticated C++ review/confirm/queue API: port and membership via background supervisor')
        else:
            print('[INFO] Phase 3 not run: URF_ACTIVATION_TEST_BINARY not supplied', flush=True)
    finally:
        # Restore only this disposable fixture, not an operator installation.
        subprocess.run(['systemctl', 'stop', 'urf-config-supervisor.service'], timeout=120, check=False)
        svc('stop', 'urfd-ng.service')
        if swapped or BIN.read_bytes() != original_bin:
            m.atomic(BIN, original_bin)
            BIN.chmod(0o755)
        m.atomic(INI, original)
        m.atomic(policy_path, original_policy)
        for p in (marker, draft, queue, journal, history):
            m.remove(p)
        svc('start', 'urfd-ng.service')
        svc('start', 'urf-config-supervisor.service')
        m.wait(lambda: runner.cycle(m, INI, STATE).get('healthy'), 120)
    require(BIN.read_bytes() == original_bin, 'Installed binary not restored')
    ok('Fixture restored: original binary, INI, policy; activation disarmed')


if __name__ == '__main__':
    main()
