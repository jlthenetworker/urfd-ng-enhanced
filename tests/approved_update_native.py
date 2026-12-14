"""Exercise compiled Admin update commands in a scratch-root/jail (Linux only).

Run in a fresh user+mount+network namespace with only loopback up:
  unshare -Urmn --propagation private sh -ec 'ip link set lo up; exec python3 "$@"' \
      smoke tests/approved_update_native.py /path/to/built/urfd
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import stat
import subprocess
import tempfile
import time

from approved_update_fixture import approve_fixture
from mmdvm_startup_smoke import Ini, port, request
from test_approved_updates import signed_repo
import approved_updates as updates

ROOT = Path(__file__).resolve().parents[1]
CONFIG = '/usr/local/etc/urfd-ng/urfd.ini'
STATE = 'var/lib/urf-config-supervisor/approved-update'
INSTALLED = '1' * 40
CANDIDATE = 'a' * 40
APPROVAL = 'e' * 40
OTHER_APPROVAL = APPROVAL[:-1] + 'f'
STATUS = 'software_update_status'
REQUEST = 'software_update_request'
CONFIRMED = {'candidate': CANDIDATE, 'approval': APPROVAL, 'confirmation': 'UPDATE'}


def prepare_jail(root, urfd):
    # Copy only the executable and its dynamic libraries; the child is chrooted
    # before launch and has no path to the host's state, system commands or INI.
    shutil.copy2(urfd, root / 'urfd')
    deps = subprocess.check_output(['ldd', urfd], text=True)
    assert 'not found' not in deps, deps
    for match in re.finditer(r'^\s*(?:(\S+) => )?(/\S+) \(', deps, re.M):
        source = Path(match[2])
        dest = root / ('deps/' + source.name if match[1] else str(source).lstrip('/'))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)

    generate = runpy.run_path(str(ROOT / 'installer/configure.py'))['generate']
    files = generate('URF999', 'http://127.0.0.1/', protocols=('M17',), data_dir='/data')
    cfg = Ini(interpolation=None)
    cfg.read_string(files['urfd.ini'])
    admin_port, ws_port = port(socket.SOCK_STREAM), port(socket.SOCK_STREAM)
    while ws_port == admin_port:
        ws_port = port(socket.SOCK_STREAM)
    cfg['Admin']['Port'] = str(admin_port)
    cfg['WebSocket']['Port'] = str(ws_port)
    cfg['M17']['Port'] = str(port(socket.SOCK_DGRAM))
    for section in ('DMR ID DB', 'NXDN ID DB', 'YSF TX/RX DB'):
        if cfg.has_section(section):
            cfg[section]['Mode'] = 'file'
    data = root / 'data'
    data.mkdir()
    for name, value in files.items():
        private_write(data / name, value)
    config = root / CONFIG.lstrip('/')
    config.parent.mkdir(parents=True)
    with config.open('w') as out:
        cfg.write(out)
    config.chmod(0o600)
    os.link(config, root / 'other.ini')
    return admin_port, cfg['Admin']['Password']


def private_write(path, value):
    with open(path, 'w', opener=lambda p, flags: os.open(p, flags, 0o600)) as out:
        out.write(value)


@contextmanager
def run(root, admin_port, password, config):
    def enter_jail():
        os.chroot(root)
        os.chdir('/')

    with (root / 'reflector.log').open('w+') as log:
        process = subprocess.Popen(['/urfd', config], preexec_fn=enter_jail,
                                   env={'LD_LIBRARY_PATH': '/deps'}, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    auth = request(admin_port, cmd='auth', user='admin', password=password)
                    break
                except (ConnectionRefusedError, ConnectionResetError):
                    if process.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        raise AssertionError('Synthetic reflector did not start\n' + log.read()[-2500:]) from None
                    time.sleep(0.05)
            assert auth['status'] == 'ok', 'Synthetic Admin login failed'
            yield lambda cmd, **params: request(admin_port, cmd=cmd, token=auth['token'], **params)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise


def worker_status(**overrides):
    return dict({'format': 1, 'mode': 'manual', 'phase': 'available', 'installed': INSTALLED,
                 'candidate': CANDIDATE, 'approval': APPROVAL, 'checked_at': int(time.time())}, **overrides)


def check_applying_lifetime(state, admin):
    status = state / 'status.json'
    original = status.read_text()
    worker_lock = state / 'worker.lock'
    private_write(worker_lock, '')
    applying = worker_status(phase='applying', checked_at=int(time.time()) - 901)
    private_write(status, json.dumps(applying))
    try:
        for mode in ('manual', 'automatic'):
            applying['mode'] = mode
            private_write(status, json.dumps(applying))
            with worker_lock.open('r') as worker:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert admin(STATUS) == dict(status='ok', availability='busy', **applying), (
                    'A long-running host update must remain visible')
                assert admin(REQUEST, **CONFIRMED)['code'] == ('update_busy' if mode == 'manual' else 'update_unavailable')
                assert not (state / 'request.json').exists()
            assert admin(STATUS) == dict(status='ok', availability='read_only', **dict(applying, phase='interrupted')), (
                'An abandoned update must remain visible and require reconciliation')
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            assert not (state / 'request.json').exists()
    finally:
        private_write(status, original)
        worker_lock.unlink()
    print('[PASS] Long-running updates remain visible; abandoned updates require reconciliation', flush=True)


@contextmanager
def read_only(path):
    # Mount only the scratch fixture onto itself, never an installed path.
    subprocess.run(['mount', '--bind', path, path], check=True)
    try:
        subprocess.run(['mount', '-o', 'remount,bind,ro', path], check=True)
        yield
    finally:
        subprocess.run(['umount', path], check=True)


def check_worker_handoff(root, admin):
    """Use a signed local Git tag and consume an actual compiled Admin request."""
    repo, public, git, _, installed, candidate = signed_repo(root)
    approve_fixture(git, repo, 'urf-update-1', 'synthetic approval')
    approval = git('rev-parse', 'refs/tags/urf-update-1')

    class RecordingMaintenance:
        def __init__(self):
            self.calls = []
            self.digest = '1' * 64

        def receipt(self, *, create_lock=False):
            return self.digest

        def ready(self, verified):
            assert verified.sha == candidate

        def apply(self, tree, worker_fd, verified, expected_receipt, *, on_prepared):
            os.fstat(worker_fd)
            assert verified.sha == candidate
            assert verified.approval == replacement and expected_receipt == self.digest
            assert (tree / 'update.sh').read_text() == 'approved'
            assert admin(STATUS) == dict(status='ok', availability='busy', **json.loads((root / STATE / 'status.json').read_text()))
            self.calls.append(verified.sha)
            on_prepared('maintenance-backup-abcdefgh', 'c' * 64, '2' * 64)
            self.digest = '2' * 64
            return self.digest

    state = updates.State(root / STATE, verify_ancestors=False)
    native = RecordingMaintenance()
    worker = updates.Worker(state, updates.GitSource(repo.as_uri(), protocol='file'), native)
    worker.configure(installed, updates.public_key(public), 'manual')
    offered = worker.poll(apply=True)
    assert offered['phase'] == 'available' and offered['candidate'] == candidate and offered['approval'] == approval
    assert native.calls == [], 'Manual mode applied without a confirmation'
    assert admin(STATUS) == dict(status='ok', availability='ready', tag='urf-update-1', **offered)
    assert admin(REQUEST, candidate=candidate, approval=approval, confirmation='UPDATE') == dict(status='ok', queued=True)
    assert admin(STATUS)['availability'] == 'busy'
    approve_fixture(git, repo, 'urf-update-2', 'new synthetic approval for the same commit')
    replacement = git('rev-parse', 'refs/tags/urf-update-2')
    offered = worker.poll(apply=True)
    assert offered['phase'] == 'available' and offered['candidate'] == candidate and offered['approval'] == replacement
    assert admin(STATUS) == dict(status='ok', availability='ready', tag='urf-update-2', **offered)
    assert not native.calls and not (root / STATE / 'request.json').exists()
    assert admin(REQUEST, candidate=candidate, approval=approval, confirmation='UPDATE')['code'] == 'update_candidate_changed'
    assert admin(REQUEST, candidate=candidate, approval=replacement, confirmation='UPDATE') == dict(status='ok', queued=True)
    done = worker.poll(apply=True)
    assert native.calls == [candidate]
    assert done['phase'] == 'updated' and done['installed'] == candidate
    assert admin(STATUS) == dict(status='ok', availability='read_only', **done)
    idle = worker.poll(apply=True)
    assert idle['phase'] == 'idle' and idle['candidate'] == idle['approval'] == '' and native.calls == [candidate]
    assert admin(STATUS) == dict(status='ok', availability='read_only', **idle)
    print('[PASS] Real signed Git reapproval through compiled Admin queue to Python worker (maintenance simulated)', flush=True)


def exercise_native(urfd):
    uid_map = Path('/proc/self/uid_map').read_text().split()
    if not (os.geteuid() == 0 and uid_map[0] == '0' and uid_map[1] != '0' and uid_map[2:] == ['1']):
        raise SystemExit('Run in a user namespace')
    if [name for _, name in socket.if_nameindex()] != ['lo']:
        raise SystemExit('Run in a loopback-only network namespace')
    with tempfile.TemporaryDirectory(prefix='approved-update-native-') as directory:
        root = Path(directory)
        admin_port, password = prepare_jail(root, urfd)
        state = root / STATE
        (root / 'var').mkdir(mode=0o755)
        (root / 'var/lib').mkdir(mode=0o755)
        state.parent.mkdir(parents=True, mode=0o700)
        state.mkdir(mode=0o700)
        policy, status, lock, queued = [state / f for f in ('policy.json', 'status.json', 'request.lock', 'request.json')]
        private_write(lock, '')
        good = worker_status()
        missing_approval = dict(good)
        del missing_approval['approval']
        private_write(status, json.dumps(missing_approval))
        ready = dict(status='ok', availability='ready', **good)
        unavailable = dict(status='ok', availability='unavailable')
        with run(root, admin_port, password, CONFIG) as admin:
            assert request(admin_port, cmd=STATUS)['code'] == 'auth'
            assert request(admin_port, cmd=REQUEST, **CONFIRMED)['code'] == 'auth'
            assert admin(STATUS) == unavailable, 'No private policy means unavailable'
            private_write(policy, '{}')  # Admin checks presence only; the host owns policy semantics.
            assert admin(STATUS) == unavailable, 'An available revision without its signed approval is not an offer'
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            private_write(status, json.dumps(good))
            actual = admin(STATUS)
            assert actual == ready, actual
            sidecar = state / 'offer-tag.json'
            label = dict(format=1, tag='urf-update-007', candidate=CANDIDATE,
                         approval=APPROVAL, checked_at=good['checked_at'])
            private_write(sidecar, json.dumps(label))
            assert admin(STATUS) == dict(ready, tag='urf-update-007')
            for change in (dict(approval=OTHER_APPROVAL), dict(candidate=INSTALLED),
                           dict(checked_at=int(good['checked_at']) - 1), dict(tag='urf-update-7\n'),
                           dict(tag='urf-update-' + '9' * 1024), dict(extra=True)):
                private_write(sidecar, json.dumps(dict(label, **change)))
                assert admin(STATUS) == ready
            private_write(sidecar, '{"tag":"urf-update-99",' + json.dumps(label)[1:])
            assert admin(STATUS) == ready
            sidecar.unlink()
            print('[PASS] Authenticated native status, policy opt-in and public-field allowlist', flush=True)

            check_applying_lifetime(state, admin)

            for override in (dict(checked_at=int(time.time()) - 901), dict(checked_at=2**64 - 1), dict(candidate='A' * 40),
                             dict(candidate=INSTALLED), dict(approval=''), dict(approval=APPROVAL.upper()),
                             dict(phase='unknown'), dict(format=1.0),
                             dict(private_detail='not for Admin')):
                private_write(status, json.dumps(worker_status(**override)))
                assert admin(STATUS) == unavailable
                assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            for contents in ('{' * 4097, json.dumps(good) + '\0{}', '{"mode":"automatic",' + json.dumps(good)[1:]):
                private_write(status, contents)
                assert admin(STATUS) == unavailable
            status.unlink()
            os.mkfifo(status, 0o600)
            assert admin(STATUS) == unavailable  # no wait for a FIFO writer
            status.unlink()
            status.symlink_to(policy)
            assert admin(STATUS) == unavailable
            status.unlink()
            private_write(status, json.dumps(good))
            alias = state / 'hardlink'
            os.link(status, alias)
            assert admin(STATUS) == unavailable
            alias.unlink()
            status.chmod(0o640)
            assert admin(STATUS) == unavailable
            status.chmod(0o600)
            state.parent.chmod(0o755)
            assert admin(STATUS) == unavailable
            state.parent.chmod(0o700)
            moved = state.rename(state.with_name('moved'))
            state.symlink_to(moved, target_is_directory=True)
            assert admin(STATUS) == unavailable
            state.unlink()
            moved.rename(state)
            print('[PASS] Stale/invalid status, oversized files, FIFO, links and wrong modes fail closed', flush=True)

            lock.unlink()
            assert admin(STATUS) == dict(ready, availability='read_only')
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            private_write(lock, '')
            with read_only(state):
                assert admin(STATUS) == dict(ready, availability='read_only')
                assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            private_write(status, json.dumps(worker_status(mode='automatic')))
            assert admin(STATUS)['availability'] == 'read_only'
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
            private_write(status, json.dumps(good))
            for invalid, code in ((dict(candidate=CANDIDATE), 'update_invalid'),
                                  (dict(candidate=CANDIDATE, confirmation='UPDATE'), 'update_invalid'),
                                  (dict(CONFIRMED, confirmation='update'), 'update_invalid'),
                                  (dict(CONFIRMED, candidate=CANDIDATE.upper()), 'update_invalid'),
                                  (dict(CONFIRMED, approval=APPROVAL.upper()), 'update_invalid'),
                                  (dict(CONFIRMED, extra=True), 'update_invalid'),
                                  (dict(CONFIRMED, candidate='b' * 40), 'update_candidate_changed')):
                assert admin(REQUEST, **invalid)['code'] == code
                assert not queued.exists()
            private_write(status, json.dumps(dict(good, approval=OTHER_APPROVAL)))
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_candidate_changed', 'Same commit, different approval'
            assert not queued.exists()
            assert admin(STATUS) == dict(ready, approval=OTHER_APPROVAL)
            private_write(status, json.dumps(good))
            queued.symlink_to('no-target')
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_busy'
            assert os.readlink(queued) == 'no-target'
            queued.unlink()
            with lock.open('r+') as worker:
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert admin(STATUS) == dict(ready, availability='busy')
                assert admin(REQUEST, **CONFIRMED)['code'] == 'update_busy'
                assert not queued.exists()
            with ThreadPoolExecutor(max_workers=2) as commands:
                results = list(commands.map(lambda _: admin(REQUEST, **CONFIRMED), range(2)))
            assert dict(status='ok', queued=True) in results, results
            assert sum(reply.get('code') == 'update_busy' for reply in results) == 1, results
            metadata = queued.stat()
            body = queued.read_bytes()
            assert stat.S_IMODE(metadata.st_mode) == 0o600 and metadata.st_nlink == 1 and metadata.st_uid == 0
            assert json.loads(body) == dict(format=1, candidate=CANDIDATE, approval=APPROVAL)
            assert admin(STATUS) == dict(ready, availability='busy')
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_busy'
            assert queued.stat().st_ino == metadata.st_ino and queued.read_bytes() == body
            expired_offer = dict(good, checked_at=int(time.time()) - 901)
            private_write(status, json.dumps(expired_offer))
            assert admin(STATUS) == dict(status='ok', availability='busy', **expired_offer), (
                'A queued request remains pending when the offer ages out')
            expired_request = int(time.time()) - 901
            os.utime(queued, (expired_request, expired_request))
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_busy', 'Only the worker may expire the queue'
            assert queued.stat().st_ino == metadata.st_ino and queued.read_bytes() == body
            assert sorted(p.name for p in state.iterdir()) == ['policy.json', 'request.json', 'request.lock', 'status.json']
            print('[PASS] Exact revision/approval, lock contention, one atomic queue and worker-owned expiry', flush=True)
            for file in (queued, status, policy):
                file.unlink()
            check_worker_handoff(root, admin)
        with run(root, admin_port, password, '/other.ini') as admin:
            assert admin(STATUS) == unavailable
            assert admin(REQUEST, **CONFIRMED)['code'] == 'update_unavailable'
        print('[PASS] Alternate config path cannot use the native updater', flush=True)


if __name__ == '__main__':
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('urfd', type=Path)
    exercise_native(args.parse_args().urfd.resolve())
