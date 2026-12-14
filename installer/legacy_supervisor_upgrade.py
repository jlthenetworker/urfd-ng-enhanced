"""Convert a recognized Lighttpd supervisor to monitor-only before signed bootstrap.

This is not discovery of arbitrary legacy code. The only supported predecessor
is the reviewed stock monitor, engine and unit identified below. No executable,
INI, dashboard or unit is installed/changed here. The trusted outer command owns
publisher verification and operator confirmation; prepare() never writes.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import importlib._bootstrap_external
import importlib.machinery
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import subprocess
import tempfile
import time

import approved_update_lighttpd as lighttpd
import maintenance as m
import wizard as w

Refused = lighttpd.Refused


class _Restored(Refused):
    """Failed migration with the prior state verified and checkpoint retired."""


SUPERVISOR = 'urf-config-supervisor.service'
PYTHON = Path('/usr/bin/python3')
MARKER = b'production-v1\n'
ATTEMPT = m.SUPERVISOR_MIGRATION
LIMIT = lighttpd.STATE_LIMIT
ERRORS = lighttpd.ERRORS
START_TIMEOUT = 35
ENV_LIMIT = 256 * 1024
SYSTEMD = 'org.freedesktop.systemd1'
SYSTEMD_PATH = '/org/freedesktop/systemd1'
SUPERVISOR_OBJECT = SYSTEMD_PATH + '/unit/urf_2dconfig_2dsupervisor_2eservice'
UNIT_ENVIRONMENT = {'Environment': 'as', 'EnvironmentFiles': 'a(sb)',
                    'PassEnvironment': 'as', 'UnsetEnvironment': 'as'}
# Reviewed files from the distribution monitor (repository base 1c1122f70f2c).
# Pinned here rather than trusting files supplied by a downloaded approval.
SCRIPT_SHA = 'd17cf88002006e66b649de770d41487497485def68f0a0db3ba6036b98fd347f'
ENGINE_SHA = '9dbd1d774cb15a6eeea7137287c886cbf4a6fa781162880881ddff6507f2f983'
UNIT_SHA = '3525580ee200e96f286e35c6f7c2f5a6399032eb190e8da31934687e5d87915e'
SERVICE_DEFAULTS = lighttpd.REFLECTOR_DEFAULT_PROPERTIES | {'Restart': 'on-failure', 'ProtectHome': 'yes'}
# PrivateTmp adds mount edges (Requires on older systemd, Wants on newer)
# and tmpfiles ordering; journal output also adds journald socket ordering.
PRIVATE_TMP_MOUNTS = {'-.mount', 'tmp.mount', 'var.mount', 'var-tmp.mount'}
SERVICE_EDGES = {
    'Requires': {'sysinit.target', 'system.slice'} | PRIVATE_TMP_MOUNTS, 'Wants': PRIVATE_TMP_MOUNTS,
    'WantedBy': {'multi-user.target'}, 'Conflicts': {'shutdown.target'},
    'ConflictedBy': {'shutdown.target'},
    'After': {'basic.target', 'system.slice', 'sysinit.target', lighttpd.REFLECTOR,
              'systemd-journald.socket', 'systemd-tmpfiles-setup.service'} | PRIVATE_TMP_MOUNTS,
    'Before': {'shutdown.target', 'multi-user.target'},
}
OUTBOUND = frozenset(('xlxpeer', 'brandmeister', 'openbridge', 'usrp', 'svxreflector', 'dcsclient',
                      'dextraclient', 'dplusclient', 'ysfclient'))


@dataclass(frozen=True, repr=False)
class _File:
    raw: bytes
    stamp: tuple


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _read(path, mode, limit=LIMIT, *, optional=False, replaceable=True):
    m.safe_parents(path)
    try:
        path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    with m._native_file(path, mode, limit=limit, replaceable=replaceable) as (stream, stamp):
        return _File(m._read_bounded(stream, limit), stamp)


def _absent(path, message):
    m.safe_parents(path)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise Refused(message)


def _environment_properties(path, interface, properties):
    # Read the typed loaded properties; systemctl's human-readable output
    # can omit an empty array. Never print environment values or stderr.
    result = subprocess.run(
        ['/usr/bin/busctl', '--system', '--json=short', 'get-property', SYSTEMD, path,
         SYSTEMD + '.' + interface, *properties], cwd='/',
        env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': '/'}, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding='utf-8', timeout=5)
    if result.returncode or len(result.stdout) > ENV_LIMIT:
        raise Refused('Cannot verify legacy supervisor interpreter environment')
    lines = result.stdout.split('\n')
    if len(lines) != len(properties) + 1 or lines[-1] != '':
        raise Refused('Cannot verify legacy supervisor interpreter environment')
    values = []
    for line, signature in zip(lines, properties.values()):
        value = json.loads(line)
        if (not isinstance(value, dict) or value.keys() != {'type', 'data'}
                or value['type'] != signature or not isinstance(value['data'], list)):
            raise Refused('Cannot verify legacy supervisor interpreter environment')
        values.append(value['data'])
    return values


def _no_interpreter_override(entries):
    names = set()
    for entry in entries:
        name, sep, value = entry.partition(b'=')
        if (not sep or not re.fullmatch(rb'[A-Za-z_][A-Za-z_0-9]*', name) or name in names
                or (name.startswith(b'PYTHON') and name != b'PYTHONDONTWRITEBYTECODE')
                or (name == b'HOME' and value != b'/root')
                or name.startswith(b'LD_') or name == b'GLIBC_TUNABLES'):
            raise Refused('Unsupported legacy supervisor interpreter environment')
        names.add(name)


def _verify_engine_cache():
    # The stock non-isolated Python's default user-site belongs to root's
    # home. Constrain it to the real /root covered by ProtectHome=yes.
    if pwd.getpwuid(0).pw_dir != '/root' or not stat.S_ISDIR(Path('/root').lstat().st_mode):
        raise Refused('Unsupported legacy supervisor interpreter environment')
    manager, = _environment_properties(SYSTEMD_PATH, 'Manager', {'Environment': 'as'})
    _no_interpreter_override(entry.encode('utf-8') for entry in manager)
    # The pinned supervisor calls SourceFileLoader.exec_module(), which can
    # read a matching cache even if Python is told not to *write* bytecode.
    cache = w.STATE / '__pycache__'
    m.safe_parents(cache)
    try:
        info = cache.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise Refused('Unsafe legacy supervisor bytecode cache directory')
    # Accept only the cache the same stock interpreter would produce for the
    # pinned source. Compare bytes, never load/unmarshal the cached payload.
    fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        stamp = m._file_stamp(info)
        if m._file_stamp(os.fstat(fd)) != stamp:
            raise Refused('Legacy supervisor bytecode cache directory changed')
        with os.scandir(fd) as entries:
            names = {e.name for e in entries if e.name.startswith('activation-engine.')
                     and e.name.endswith('.pyc')}
        if names:
            name = f'activation-engine.{sys.implementation.cache_tag}.pyc'
            if (names != {name} or not os.path.samefile('/proc/self/exe', PYTHON)
                    or sys.implementation.name != 'cpython'):
                raise Refused('Unverified legacy supervisor engine bytecode cache present; no automatic migration')
            path = w.STATE / 'activation-engine.py'
            source = _read(path, 0o600, 65536)
            cached = _read(cache / name, 0o600, 1024 * 1024)
            if source is None or cached is None or _sha(source.raw) != ENGINE_SHA:
                raise Refused('Unverified legacy supervisor engine bytecode cache present; no automatic migration')
            loader = importlib.machinery.SourceFileLoader('activation_engine', str(path))
            code = loader.source_to_code(source.raw, str(path), _optimize=0)
            encode = getattr(importlib._bootstrap_external, '_code_to_timestamp_pyc', None)
            if not callable(encode):
                raise Refused('Cannot verify bytecode for this Python version')
            expected = encode(code, source.stamp[-2] // 1_000_000_000, len(source.raw))
            if cached.raw != expected:
                raise Refused('Unverified legacy supervisor engine bytecode cache present; no automatic migration')
        if m._file_stamp(cache.lstat()) != stamp:
            raise Refused('Legacy supervisor bytecode cache directory changed')
    finally:
        os.close(fd)


def _marker():
    return w.DATA / 'urfd.ini.activation-enabled'


def _policy_path():
    return w.STATE / 'health-policy.json'


def _guard_state(*, in_attempt=False):
    lighttpd._layout()
    lighttpd._require_no_receipt()
    for suffix in ('.general-draft.json', '.activation-request.json', '.activation-transaction.json'):
        _absent(w.DATA / ('urfd.ini' + suffix), 'Resolve existing native draft or activation state before migration')
    _absent(w.STATE / 'transaction.json', 'Resolve supervisor recovery before migration')
    if not in_attempt:
        _absent(w.STATE / ATTEMPT, 'Unresolved supervisor migration; inspect private recovery evidence')
    # A signed offer can already have recorded an approval floor; neither it
    # nor any future request or receipt is part of this migration's write set.
    state = w.STATE / 'approved-update'
    if os.path.lexists(state):
        for name in ('bootstrap.json', 'attempt.json', 'policy.json', 'request.json', 'status.json'):
            _absent(state / name, 'Existing approved-update lifecycle state; inspect before migration')


def _ini_health_inputs(raw, *, missing_policy):
    # The C++ reader takes the section name up to the first closing bracket;
    # do not use a looser section parser to infer that a bridge is disabled.
    current = None
    sections = {}
    for line in raw.decode('utf-8').split('\n'):
        line = line.strip(' \t\r')
        if not line or line.startswith(('#', ';')):
            continue
        if line.startswith('['):
            name, end, rest = line[1:].partition(']')
            folded = name.strip().casefold()
            relevant = folded == 'transcoder' or (missing_policy and
                        (folded.startswith('mmdvmclient') or folded in OUTBOUND))
            current = None
            if relevant:
                if (not end or (rest.strip() and not rest.lstrip().startswith(('#', ';')))
                        or folded in sections):
                    raise Refused('Ambiguous bridge or transcoder configuration')
                current = sections.setdefault(folded, [])
            continue
        if current is not None:
            key, eq, value = line.partition('=')
            if eq:
                current.append((key.strip(), value.partition('#')[0].strip()))
    ports = [value for key, value in sections.get('transcoder', []) if key == 'Port']
    if len(ports) != 1 or not re.fullmatch(r'[0-9]{1,5}', ports[0]) or int(ports[0]) > 65535:
        raise Refused('An unambiguous native transcoder port is required')
    port = int(ports[0])
    if missing_policy and (port or any(
            [v for k, v in items if k == 'Enable'] != ['false']
            for name, items in sections.items() if name != 'transcoder')):
        raise Refused('Existing health policy required for configured bridges or enabled transcoder')
    return port


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON fields')
    return result


def _bad_constant(_):
    raise ValueError('Nonstandard JSON constant')


def _monitor_policy(ini, original):
    port = _ini_health_inputs(ini, missing_policy=original is None)
    if original is None:
        return b'{"activation_allowed":false,"required_bridge_names":[],"required_transcoder_sessions":0}\n'
    raw = original.raw.decode('utf-8')
    decoder = json.JSONDecoder(object_pairs_hook=_json_object, parse_constant=_bad_constant)
    policy = decoder.decode(raw)
    if not isinstance(policy, dict) or type(policy.get('activation_allowed')) is not bool:
        raise Refused('Unsupported legacy health policy activation setting')
    names = policy.get('required_bridge_names')
    count = policy.get('required_transcoder_sessions')
    # Same shape as verify_admin() and required_tc_sessions() in the pinned
    # supervisor and engine. A valid explicit policy is not derived from INI.
    if (not isinstance(names, list) or any(not isinstance(n, str) or not n for n in names)
            or len(set(names)) != len(names) or type(count) is not int or not 0 <= count <= 26
            or bool(count) != bool(port)):
        raise Refused('Existing supervisor health requirements are invalid or incomplete')
    if policy['activation_allowed'] is False:
        return original.raw
    # Change only the top-level boolean token. Keep all other policy bytes,
    # including extension fields, numeric literals and operator formatting.
    whitespace = re.compile(r'[ \t\r\n]*')
    def advance(offset):
        match = whitespace.match(raw, offset)
        return match.end() if match else offset

    offset = advance(0) + 1
    while True:
        key, end = decoder.raw_decode(raw, advance(offset))
        start = advance(advance(end) + 1)  # skip the already-validated colon
        _, end = decoder.raw_decode(raw, start)
        if key == 'activation_allowed':
            return (raw[:start] + 'false' + raw[end:]).encode('utf-8')
        offset = advance(end) + 1  # skip the already-validated comma


def _supervisor_unit():
    keys = ('FragmentPath', 'UnitFileState', 'ExecStart', 'ExecStartEx', 'PAMName', *SERVICE_DEFAULTS,
            *lighttpd.REFLECTOR_EMPTY_PROPERTIES, *SERVICE_EDGES)
    props = lighttpd._unit(SUPERVISOR, 'InvocationID', 'ControlPID', 'ControlGroup', 'Job', *keys)
    if (props['LoadState'] != 'loaded' or props['UnitFileState'] not in ('enabled', 'disabled', 'static')
            or any(props[k] != v for k, v in SERVICE_DEFAULTS.items())
            or any(props[k] for k in lighttpd.REFLECTOR_EMPTY_PROPERTIES)
            or any(set(props[k].split()) - allowed for k, allowed in SERVICE_EDGES.items())):
        raise Refused('Unsupported loaded systemd lifecycle for legacy supervisor')
    path = Path(props['FragmentPath'])
    if not path.is_absolute() or '..' in path.parts or path.name != SUPERVISOR:
        raise Refused('Unsupported legacy supervisor unit fragment')
    fragment = _read(path, 0o644)
    if fragment is None or _sha(fragment.raw) != UNIT_SHA:
        raise Refused('Unknown legacy supervisor unit fragment')
    exe = re.escape(str(w.SUP))
    start = r'\{ path=' + exe + r' ; argv\[\]=' + exe
    meta = r' ; start_time=\[[^;{}]*\] ; stop_time=\[[^;{}]*\] ; pid=[0-9]+ ; code=[^;{}]* ; status=[^;{}]* \}'
    for key, flags in (('ExecStart', 'ignore_errors=no'), ('ExecStartEx', 'flags=')):
        if not re.fullmatch(start + ' ; ' + flags + meta, props[key]):
            raise Refused('Unsupported loaded ExecStart for legacy supervisor')
    if props['PAMName'] or any(_environment_properties(SUPERVISOR_OBJECT, 'Service', UNIT_ENVIRONMENT)):
        raise Refused('Unsupported loaded legacy supervisor interpreter environment')
    # systemd dependency lists are unordered and can be reordered across stop/start.
    # Compare their exact membership, but keep every scalar property exact.
    contract = tuple(frozenset(props[k].split()) if k in SERVICE_EDGES else props[k]
                     for k in keys if k not in ('ExecStart', 'ExecStartEx'))
    return props, (fragment.stamp, contract)


def _running(props):
    if props['Job'] not in ('', '0') or props.get('ControlPID', '0') != '0':
        raise Refused('Unexpected pending job for legacy installation')
    return lighttpd._running(props), lighttpd._invocation(props)


def _supervisor_exec(pid):
    proc = lighttpd.PROC / str(pid)
    expected = os.fsencode(PYTHON) + b'\0' + os.fsencode(w.SUP) + b'\0'
    try:
        with (proc / 'cmdline').open('rb') as stream:
            if stream.read(len(expected) + 1) != expected or not os.path.samefile(proc / 'exe', PYTHON):
                return False
        with (proc / 'environ').open('rb') as stream:
            raw = stream.read(ENV_LIMIT + 1)
        if len(raw) > ENV_LIMIT or (raw and not raw.endswith(b'\0')):
            raise Refused('Cannot verify running legacy supervisor interpreter environment')
        _no_interpreter_override(raw[:-1].split(b'\0') if raw else ())
        return True
    except (FileNotFoundError, ProcessLookupError):
        return False


def _predates_process(pid, *files):
    # A digest of the file currently on disk does not attest the bytes a
    # long-running daemon loaded. /proc stat field 22 is start time in clock
    # ticks since boot. Round down and use both ctime and mtime so replacing a
    # file while preserving mtime is still a refusal on a normal system clock.
    with (lighttpd.PROC / str(pid) / 'stat').open('rb') as stream:
        raw = stream.read(4096)
    prefix, sep, rest = raw.rpartition(b') ')
    fields = rest.split()
    if (not sep or not prefix.startswith(f'{pid} ('.encode()) or not raw.endswith(b'\n')
            or len(fields) < 20):
        raise Refused('Unavailable legacy process start evidence')
    ticks = int(fields[19])
    elapsed = ticks * 1_000_000_000 // os.sysconf('SC_CLK_TCK')
    now = time.time_ns()
    since_boot = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return 0 < elapsed <= since_boot and all(max(file.stamp[-2:]) < now - since_boot + elapsed for file in files)


def _other_services():
    if lighttpd._unit('urf-review-web.service')['LoadState'] != 'not-found':
        raise Refused('Conflicting wizard web service in Lighttpd layout')
    ref, contract = lighttpd._reflector_unit()
    reflector = _running(ref)
    if not lighttpd._exec_ready(reflector[0]):
        raise Refused('Running reflector does not use the supported native binary and INI')
    web = _running(lighttpd._unit('lighttpd.service', 'InvocationID', 'Job'))
    return reflector, contract, web


@dataclass(frozen=True, repr=False)
class _Protected:
    ini: _File
    script: _File
    engine: _File
    artifacts: tuple


def _protected():
    ini = _read(lighttpd._ini(), 0o600, 1024 * 1024, replaceable=False)
    if ini is None:
        raise Refused('Canonical native INI required for supervisor migration')
    lighttpd._native_features(ini.raw)
    script = _read(w.SUP, 0o755, optional=True)
    engine = _read(w.STATE / 'activation-engine.py', 0o600, 65536, optional=True)
    if (script is None or _sha(script.raw) != SCRIPT_SHA or engine is None or _sha(engine.raw) != ENGINE_SHA):
        raise Refused('Legacy supervisor or engine is missing or does not match the reviewed monitor; no automatic migration')
    artifacts = tuple((name, _sha(data)) for name, data in lighttpd._read_artifacts().items())
    return _Protected(ini, script, engine, artifacts)


@dataclass(frozen=True, repr=False)
class Plan:
    """Opaque, in-process preflight evidence; do not serialize or log it."""
    _protected: _Protected
    _super: tuple
    _contract: tuple
    _other: tuple
    _marker: _File | None
    _policy: _File | None
    _target_policy: bytes

    @property
    def removes_marker(self):
        return self._marker is not None

    @property
    def creates_policy(self):
        return self._policy is None


def _snapshot(*, in_attempt=False):
    _guard_state(in_attempt=in_attempt)
    protected = _protected()
    props, contract = _supervisor_unit()
    _verify_engine_cache()
    sup = _running(props)
    if not _supervisor_exec(sup[0]):
        raise Refused('Running legacy supervisor does not use the reviewed entry point')
    if not _predates_process(sup[0], protected.script, protected.engine):
        raise Refused('Supervisor files changed since its running invocation; no automatic migration')
    others = _other_services()
    marker = _read(_marker(), 0o600, 128, optional=True)
    if marker is not None and marker.raw != MARKER:
        raise Refused('Unknown legacy activation marker; no automatic migration')
    policy = _read(_policy_path(), 0o600, optional=True)
    target_policy = _monitor_policy(protected.ini.raw, policy)
    if policy is None and not _predates_process(others[0][0], protected.ini):
        raise Refused('Reflector INI changed since its current invocation; cannot infer an empty health policy')
    return Plan(protected, sup, contract, others, marker, policy, target_policy)


def prepare():
    """Return a read-only Plan, None for a ready monitor, or raise Refused."""
    lighttpd._root()
    try:
        with _locks(create=False):
            plan = _snapshot()
            if not plan.removes_marker and plan._policy and plan._policy.raw == plan._target_policy:
                report = _read(w.STATE / 'health.json', 0o600, optional=True)
                current_since = max(plan._policy.stamp[-1], plan._protected.ini.stamp[-1]) / 1_000_000_000
                if not _report(report, None, current_since, plan._other[0][0],
                               mode='distribution-review-monitor', require_health=True):
                    raise Refused('Already monitor-only but fresh healthy supervisor verification failed')
                return None
            return plan
    except ERRORS as exc:
        lighttpd.tx._raise_refusal(exc)


@contextmanager
def _lock(path, *, create):
    # maintenance.locked() intentionally rejects even the recognized marker;
    # keep its native lock checks here without relaxing the common guard.
    m.safe_parents(path)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    except FileNotFoundError:
        if create:
            raise
        yield
        return
    try:
        s = os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_nlink != 1
                or stat.S_IMODE(s.st_mode) != 0o600):
            raise Refused('Unsafe native supervisor or INI lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(s, path.lstat()):
            raise Refused('Native supervisor or INI lock changed')
        yield
    finally:
        os.close(fd)


@contextmanager
def _locks(*, create):
    # Engine.__init__ takes the supervisor lock before transaction_guard takes
    # the shared INI lock. Both are nonblocking; no lock spans confirmation.
    with _lock(w.STATE / 'transaction.lock', create=create), \
            _lock(w.DATA / 'urfd.ini.transaction.lock', create=create):
        yield


def _encode(fields):
    return (json.dumps(fields, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def _backup(plan):
    lighttpd._replaceable_parent(w.STATE / ATTEMPT)
    base = Path(tempfile.mkdtemp(prefix='legacy-supervisor-backup-', dir=w.STATE))
    contents = {}
    if plan._marker is not None:
        contents[_marker().name] = plan._marker.raw
    if plan._policy is not None:
        contents[_policy_path().name] = plan._policy.raw
    inventory = _encode({'format': 1, 'backup': base.name,
                         'previous_marker': _sha(plan._marker.raw) if plan._marker else None,
                         'previous_policy': _sha(plan._policy.raw) if plan._policy else None,
                         'monitor_policy': _sha(plan._target_policy), 'ini': _sha(plan._protected.ini.raw),
                         'supervisor': SCRIPT_SHA, 'engine': ENGINE_SHA, 'unit': UNIT_SHA})
    contents['inventory.json'] = inventory
    for name, raw in contents.items():
        w.write_new(base / name, raw)
    m.fsync_dir(base)
    m.fsync_dir(w.STATE)
    if any(m.read_native(base / name, 0o600, LIMIT, replaceable=True) != raw for name, raw in contents.items()):
        raise Refused('Private migration backup could not be verified')
    record = _encode({'format': 1, 'backup': base.name, 'inventory_sha256': _sha(inventory)})
    path = w.STATE / ATTEMPT
    w.write_new(path, record)
    m.fsync_dir(w.STATE)
    journal = _read(path, 0o600)
    if journal is None or journal.raw != record:
        raise Refused('Private supervisor migration checkpoint could not be verified')
    return base, journal


def _checkpoint_unchanged(journal):
    if _read(w.STATE / ATTEMPT, 0o600) != journal:
        raise Refused('Migration checkpoint changed; inspect recovery evidence')


def _finish(base, journal, result):
    _checkpoint_unchanged(journal)
    raw = _encode({'result': result})
    outcome = base / 'result.json'
    w.write_new(outcome, raw)
    m.fsync_dir(base)
    if m.read_native(outcome, 0o600, LIMIT, replaceable=True) != raw:
        raise Refused('Migration outcome could not be verified')
    (w.STATE / ATTEMPT).unlink()
    m.fsync_dir(w.STATE)


def _service_state(plan):
    props, contract = _supervisor_unit()
    if contract != plan._contract or _other_services() != plan._other:
        raise Refused('Supervisor lifecycle contract, reflector or Lighttpd invocation changed')
    return props


def _quiet(plan, *, allow_failed=False):
    props = _service_state(plan)
    state = props['ActiveState'], props['SubState']
    quiet_state = state == ('inactive', 'dead') or (allow_failed and state == ('failed', 'failed'))
    if (not quiet_state or props['MainPID'] != '0' or props['ControlPID'] != '0'
            or props['ControlGroup'] != '' or props['Job'] not in ('', '0')):
        raise Refused('Cannot establish supervisor is stopped')


def _change_service(action):
    lighttpd._systemctl(action, SUPERVISOR, '--job-mode=ignore-dependencies')


def _live_files(plan, journal, marker, policy):
    _checkpoint_unchanged(journal)
    _guard_state(in_attempt=True)
    if (_protected() != plan._protected or _read(_marker(), 0o600, 128, optional=True) != marker
            or _read(_policy_path(), 0o600, optional=True) != policy):
        raise Refused('Native files or activation state changed during monitor migration')


def _before_write(plan, journal, marker, policy, *, allow_failed=False):
    _quiet(plan, allow_failed=allow_failed)
    _live_files(plan, journal, marker, policy)
    _verify_engine_cache()


@dataclass(repr=False)
class _Progress:
    marker: _File | None
    policy: _File | None
    started: tuple | None = None
    start_attempted: bool = False


def _report(sample, previous, when, reflector_pid, *, mode, require_health):
    if sample is None or sample == previous:
        return False
    try:
        result = json.loads(sample.raw)
        timestamp = result['timestamp']
        healthy = result['healthy']
        pid = result['pid']
        return (type(timestamp) in (int, float) and timestamp >= when and 0 <= time.time() - timestamp < 15
                and type(pid) is int and type(healthy) is bool and result['mode'] == mode
                and result['activation_enabled'] is (mode == 'distribution-activation')
                and (pid == reflector_pid and 'error' not in result if healthy else
                     not require_health and pid in (0, reflector_pid)))
    except (ValueError, KeyError, TypeError):
        return False


def _start_and_verify(plan, journal, progress, *, restored=False):
    previous_report = _read(w.STATE / 'health.json', 0o600, optional=True)
    _before_write(plan, journal, progress.marker, progress.policy,
                  allow_failed=restored and progress.start_attempted)
    not_before = time.time()
    previous_run = progress.started
    progress.started = None
    progress.start_attempted = True
    _change_service('start')
    deadline = time.monotonic() + START_TIMEOUT
    first = None
    mode = 'distribution-review-monitor'
    if restored and plan._marker and plan._policy and json.loads(plan._policy.raw)['activation_allowed']:
        mode = 'distribution-activation'
    while True:
        props = _service_state(plan)
        if (props['ActiveState'], props['SubState']) != ('activating', 'start'):
            current = _running(props)
            if (current[0] == plan._super[0] or current[1] == plan._super[1]
                    or (previous_run is not None and (current[0] == previous_run[0] or current[1] == previous_run[1]))
                    or (first is not None and first != current)):
                raise Refused('Unexpected supervisor invocation during migration')
            first = current
            if _supervisor_exec(current[0]):
                progress.started = current
                sample = _read(w.STATE / 'health.json', 0o600, optional=True)
                if _report(sample, previous_report, not_before, plan._other[0][0],
                           mode=mode, require_health=not restored):
                    _live_files(plan, journal, progress.marker, progress.policy)
                    if _running(_service_state(plan)) == current:
                        return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused('Fresh healthy monitor report was not verified')
        time.sleep(min(1, remaining))


def _install_monitor_policy(plan, journal, progress):
    path = _policy_path()
    raw = plan._target_policy
    lighttpd._replaceable_parent(path)

    def check():
        _before_write(plan, journal, progress.marker, progress.policy)

    def recorded(stamp):
        progress.policy = _File(raw, stamp)

    if progress.policy is not None:
        m.atomic(path, raw, 0o600, before_replace=check, on_replaced=recorded)
    else:
        # Publish an absent policy without clobbering a concurrent file. The
        # temporary inode is never readable from outside private state.
        with tempfile.TemporaryDirectory(prefix='.new-monitor-policy-', dir=w.STATE) as tmp:
            pending = Path(tmp) / 'policy'
            w.write_new(pending, raw)
            with pending.open('rb') as stream:
                check()
                os.link(pending, path, follow_symlinks=False)
                pending.unlink()
                recorded(m._file_stamp(os.fstat(stream.fileno())))
            m.fsync_dir(w.STATE)


def _transition(plan, journal, progress):
    _change_service('stop')
    if progress.marker is not None:
        _before_write(plan, journal, progress.marker, progress.policy)
        _marker().unlink()
        progress.marker = None  # Track unlink even if directory fsync then fails.
        m.fsync_dir(w.DATA)
    if progress.policy is None or progress.policy.raw != plan._target_policy:
        _install_monitor_policy(plan, journal, progress)
    _start_and_verify(plan, journal, progress)


def _restore(plan, journal, progress):
    # Never roll back anyone else's write or stop an unrelated invocation.
    _live_files(plan, journal, progress.marker, progress.policy)
    props = _service_state(plan)
    _verify_engine_cache()
    if props['ActiveState'] == 'active':
        current = _running(props)
        if not _supervisor_exec(current[0]):
            raise Refused('Cannot verify supervisor process during rollback')
        if current == plan._super and progress.marker == plan._marker and progress.policy == plan._policy:
            return  # Stop did not take effect; no migration write took place.
        if current != progress.started:
            raise Refused('Concurrent supervisor invocation during rollback')
        _change_service('stop')

    def check():
        # Only rollback after a start attempted by this migration can accept
        # a failed unit, and only when as quiescent as inactive/dead. Do not
        # clear failure or intervene in auto-restart, a job or a live cgroup.
        _before_write(plan, journal, progress.marker, progress.policy,
                      allow_failed=progress.start_attempted)

    check()
    if progress.policy != plan._policy:
        if plan._policy is None:
            _policy_path().unlink()
            progress.policy = None
            m.fsync_dir(w.STATE)
        else:
            def recorded(stamp):
                progress.policy = _File(plan._policy.raw, stamp)

            m.atomic(_policy_path(), plan._policy.raw, 0o600, before_replace=check, on_replaced=recorded)
    if progress.marker != plan._marker:
        check()
        if plan._marker is None:
            raise Refused('Unexpected migration marker restore target')
        w.write_new(_marker(), plan._marker.raw)
        m.fsync_dir(w.DATA)
        progress.marker = _read(_marker(), 0o600, 128)
        if progress.marker is None or progress.marker.raw != plan._marker.raw:
            raise Refused('Original marker could not be verified')
    _start_and_verify(plan, journal, progress, restored=True)


def run(plan):
    """Apply an exact Plan after external confirmation; return the private backup Path."""
    lighttpd._root()
    if type(plan) is not Plan:
        raise Refused('An exact supervisor migration plan is required')
    backup = None
    try:
        # A drifted plan must not create locks, backups or policy files.
        if _snapshot() != plan:
            raise Refused('Supervisor migration plan changed; no service action taken')
        with _locks(create=True):
            if _snapshot() != plan:
                raise Refused('Supervisor migration plan changed; no service action taken')
            backup, journal = _backup(plan)
            if _snapshot(in_attempt=True) != plan:
                raise Refused('Supervisor migration plan changed before the first service operation')
            _checkpoint_unchanged(journal)
            progress = _Progress(plan._marker, plan._policy)
            try:
                _transition(plan, journal, progress)
            except ERRORS:
                _restore(plan, journal, progress)
                _finish(backup, journal, 'restored')
                raise _Restored(f'Supervisor migration failed; prior state restored; private backup at {backup}') from None
            _finish(backup, journal, 'monitor-only')
            return backup
    except _Restored:
        raise
    except ERRORS as exc:
        if backup is not None:
            raise Refused(f'Supervisor migration not verified; inspect private recovery evidence at {backup}') from None
        lighttpd.tx._raise_refusal(exc)
