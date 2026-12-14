"""Host-owned adapter for the explicitly selected lighttpd-legacy preset.

Never load from an update candidate. This preset manages only the reflector and
seven dashboard files; it neither creates a wizard manifest nor manages a web
server. Adoption and bootstrap are explicit operator actions, not discovery or
configure steps.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

import approved_update_transaction as tx
import maintenance as m
import wizard as w

PRESET = 'lighttpd-legacy'
CONFIRM_ADOPTION = 'ADOPT VERIFIED LIGHTTPD'
CONFIRM_BOOTSTRAP = 'INSTALL VERIFIED LIGHTTPD'
WEB = Path('/var/www/html/urf')
PROC = Path('/proc')
REFLECTOR = 'urfd-ng.service'
OTHER_UNITS = ('lighttpd.service', 'urf-config-supervisor.service')
SHA1 = re.compile(r'[0-9a-f]{40}')
BACKUP_PREFIX = 'approved-update-lighttpd-backup-'
BACKUP_NAME = re.compile(re.escape(BACKUP_PREFIX) + r'[a-z0-9_]{8}')
Refused = tx.Refused
MAX_ASSET = 8 * 1024 * 1024
STATE_LIMIT = 16384
STARTUP_TIMEOUT = 90
ERRORS = (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError,
          RecursionError, subprocess.SubprocessError)
NETWORK_TARGETS = frozenset(('network.target', 'network-online.target'))
REFLECTOR_HOOK_PROPERTIES = ('ExecCondition', 'ExecStartPre', 'ExecStartPost',
                             'ExecStop', 'ExecStopPost', 'ExecReload')
REFLECTOR_EMPTY_PROPERTIES = (
    'DropInPaths', 'SourcePath', *REFLECTOR_HOOK_PROPERTIES, 'OnFailure', 'OnSuccess', 'OnFailureOf',
    'OnSuccessOf', 'Requisite', 'RequisiteOf', 'RequiredBy', 'BindsTo', 'BoundBy',
    'PartOf', 'ConsistsOf', 'Upholds', 'UpheldBy', 'PropagatesStopTo',
    'StopPropagatedFrom', 'JoinsNamespaceOf', 'Triggers', 'TriggeredBy',
)
REFLECTOR_DEFAULT_PROPERTIES = {
    'NeedDaemonReload': 'no', 'Transient': 'no', 'Type': 'simple',
    'StopWhenUnneeded': 'no', 'KillMode': 'control-group', 'FailureAction': 'none',
    'SuccessAction': 'none', 'StartLimitAction': 'none',
}


def _ini():
    return w.DATA / 'urfd.ini'


def _record():
    return w.STATE / 'approved-update-lighttpd-receipt.json'


def _artifact_paths():
    return {'urfd-ng': (w.BIN, 0o755, tx.sandbox.MAX_BINARY),
            **{name: (WEB / name, 0o644, MAX_ASSET) for name in tx.DASHBOARD}}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _encode(revision, artifacts):
    result = {'format': 1, 'preset': PRESET, 'revision': revision,
              'artifacts': {name: _sha(data) for name, data in artifacts.items()}}
    return (json.dumps(result, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def _layout():
    m.safe_parents(_record())
    if stat.S_IMODE(w.STATE.lstat().st_mode) != 0o700 or os.path.lexists(m.MANIFEST):
        raise Refused('Lighttpd preset requires private supervisor state and no wizard manifest')


def _replaceable_parent(path):
    m.safe_parents(path)
    parent = path.parent
    if parent.stat().st_gid != 0 or 'system.posix_acl_default' in os.listxattr(parent):
        raise Refused('Unsupported ownership or ACL for Lighttpd artifact directory')


def _read_artifacts():
    files = {}
    for name, (path, mode, limit) in _artifact_paths().items():
        _replaceable_parent(path)
        files[name] = m.read_native(path, mode, limit, replaceable=True)
    return files


def _native_features(ini):
    # The fixed sandbox build omits DHT and DB backends, and never installs
    # rebuilt protocol plugins. The quiet checker alone can mask DHT loss and
    # cannot verify a live plugin's ABI. Match the INI's ASCII delimiters.
    group = b''
    bootstrap = disabled_dht = False
    for line in ini.split(b'\n'):
        line = line.strip()
        if not line or line.startswith((b'#', b';')):
            continue
        if line.startswith(b'['):
            group = line[1:].partition(b']')[0]
            continue
        key, marker, value = line.partition(b'=')
        if not marker:
            continue
        key, value = key.rstrip(), value.partition(b'#')[0].strip()
        if (group, key) == (b'DHT', b'Enable'):
            if value.lower() not in (b'false', b'0'):
                raise Refused('Lighttpd preset does not support DHT-enabled builds')
            disabled_dht = True
        if (group, key) == (b'Names', b'Bootstrap') and value:
            bootstrap = True
        if (group, key) == (b'Credentials', b'Backend') and value != b'ini':
            raise Refused('Lighttpd preset only supports INI credentials')
        if (group, key) == (b'Plugins', b'Load'):
            raise Refused('Lighttpd preset does not replace protocol plugins')
    if bootstrap and not disabled_dht:
        raise Refused('Lighttpd preset cannot preserve legacy DHT bootstrap')


def _operator():
    m.require_no_activation()
    ini = m.read_native(_ini(), 0o600, 1024 * 1024)
    _native_features(ini)
    policy = m.read_native(w.STATE / 'health-policy.json', 0o600, STATE_LIMIT)
    if json.loads(policy).get('activation_allowed') is not False:
        raise Refused('Lighttpd preset requires the supervisor in monitor-only mode')
    return ini, policy


def _installed(expected=None, revision=None):
    _layout()
    if not os.path.lexists(_record()):
        raise Refused('Lighttpd preset is not adopted; verified baseline required')
    raw = m.read_native(_record(), 0o600, STATE_LIMIT, replaceable=True)
    if expected is not None and _sha(raw) != expected:
        raise Refused('Lighttpd receipt differs from the enrolled installation')
    value = json.loads(raw)
    actual = value['revision']
    if not _valid(SHA1, actual) or (revision is not None and revision != actual):
        raise Refused('Lighttpd receipt does not identify the requested revision')
    artifacts = _read_artifacts()
    if raw != _encode(actual, artifacts):
        raise Refused('Lighttpd receipt or installed software changed')
    return raw, artifacts, _operator()


def _require_no_receipt():
    try:
        _record().lstat()
    except FileNotFoundError:
        return
    raise Refused('Lighttpd preset receipt already exists; refusing to overwrite it')


def _unreconciled():
    _layout()
    _require_no_receipt()
    return None, _read_artifacts(), _operator()


def receipt(*, create_lock=False):
    """Return the validated receipt hash. Neither enrollment nor poll adopts."""
    return _receipt()


def receipt_for_revision(revision, *, create_lock=False):
    """Configure/reconcile must bind their proposed revision to this receipt."""
    if not _valid(SHA1, revision):
        raise Refused('A full verified Lighttpd revision is required')
    return _receipt(revision)


def _receipt(revision=None):
    # A successful adoption already provisions this lock. Never recreate it here.
    try:
        _layout()
        if not os.path.lexists(_record()):
            raise Refused('Lighttpd preset is not adopted; verified baseline required')
        with m.locked(create=False):
            return _sha(_installed(revision=revision)[0])
    except ERRORS as exc:
        tx._raise_refusal(exc)


def check_candidate(candidate):
    entries = candidate.entries
    required = {tx.BUILD_CONFIG, tx.REFLECTOR_PREFIX + 'Makefile'}
    dashboard = {name for name in entries if name.startswith(tx.DASHBOARD_PREFIX)}
    if (not _valid(SHA1, candidate.sha) or not required <= entries.keys()
            or dashboard != {tx.DASHBOARD_PREFIX + name for name in tx.DASHBOARD}):
        raise Refused('Candidate requires an unsupported Lighttpd layout')


def _inputs(tree, candidate):
    check_candidate(candidate)
    tree = Path(tree)

    def read_blob(path, limit):
        data = tx._read(path, limit)
        _, oid = candidate.entries[path.relative_to(tree).as_posix()]
        blob = hashlib.sha1(f'blob {len(data)}\0'.encode('ascii'), usedforsecurity=False)
        blob.update(data)
        if blob.hexdigest().encode('ascii') != oid:
            raise Refused('Worker checkout differs from the verified Git tree')
        return data

    sources = tx._reflector_sources(tree, candidate.entries, read_blob)
    artifacts = {name: read_blob(tree / (tx.DASHBOARD_PREFIX + name), MAX_ASSET) for name in tx.DASHBOARD}
    return sources, artifacts


def _systemctl(action, unit, *args):
    result = subprocess.run(['/usr/bin/systemctl', '--system', action, *args, unit],
                            cwd='/', env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': '/'},
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if action == 'show' else subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, text=True, timeout=5 if action == 'show' else 180)
    if result.returncode:
        raise RuntimeError('Lighttpd preset systemd operation failed')
    return result.stdout


def _unit(unit, *extra):
    keys = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID', *extra)
    lines = _systemctl('show', unit, '--all', '--property', ','.join(keys)).splitlines()
    result = dict(line.split('=', 1) for line in lines)
    if len(lines) != len(result):
        raise RuntimeError('Unexpected systemd service identity')
    # systemctl show --all can omit an empty job or Exec hook array; a
    # configured hook is printed and must still cause a refusal below.
    for key in ('Job', *REFLECTOR_HOOK_PROPERTIES):
        if key in extra:
            result.setdefault(key, '')
    if result.keys() != set(keys) or result['Id'] != unit:
        raise RuntimeError('Unexpected systemd service identity')
    return result


def _running(props):
    pid = int(props['MainPID'])
    if (props['LoadState'], props['ActiveState'], props['SubState']) != ('loaded', 'active', 'running') or pid <= 1:
        raise RuntimeError('Expected Lighttpd preset services are not running')
    return pid


def _reflector_fragment(path, command):
    # Permit only a small stock-style fragment. Root ownership alone does not
    # make custom lifecycle directives (e.g. RuntimeDirectory=) safe to invoke.
    if not path.is_absolute() or '..' in path.parts or path.name != REFLECTOR:
        raise Refused('Unsupported Lighttpd reflector unit path')
    raw = tx._read(path, STATE_LIMIT, replaceable=True)
    if re.search(rb'[^\x20-\x7e\t\r\n]|\\|\r(?!\n)', raw):
        raise Refused('Unsupported syntax in Lighttpd reflector unit')
    patterns = {
        '[Unit]': {'Description': r'.+', 'After': r'(?:network(?:-online)?\.target\s*)+',
                   'Wants': r'(?:network(?:-online)?\.target\s*)+'},
        '[Service]': {'Type': 'simple', 'ExecStart': re.escape(command),
                      'Restart': 'no|on-failure', 'RestartSec': r'[0-9]{1,3}s?',
                      'UMask': r'0?[0-7]{3}', 'IPAddressDeny': 'any',
                      'IPAddressAllow': r'127\.0\.0\.1/32'},
        '[Install]': {'WantedBy': r'multi-user\.target'},
    }
    section = ''
    seen = set()
    for line in raw.decode('ascii').splitlines():
        line = line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        if line in patterns:
            section = line
            continue
        name, equals, value = line.partition('=')
        name = name.strip()
        pattern = patterns.get(section, {}).get(name)
        if not equals or pattern is None or (section, name) in seen or not re.fullmatch(pattern, value.strip()):
            raise Refused('Unsupported directives in Lighttpd reflector unit')
        seen.add((section, name))
    if ('[Service]', 'ExecStart') not in seen:
        raise Refused('Missing native command in Lighttpd reflector unit')
    return raw


def _reflector_unit(expected=None):
    unit_sets = {'Requires': {'sysinit.target', 'system.slice'}, 'Wants': NETWORK_TARGETS,
                 'WantedBy': {'multi-user.target'}, 'Conflicts': {'shutdown.target'},
                 'ConflictedBy': {'shutdown.target'}}
    props = _unit(REFLECTOR, 'InvocationID', 'ControlPID', 'ControlGroup', 'Job',
                  'FragmentPath', 'ExecStart', 'ExecStartEx', 'Restart',
                  *REFLECTOR_DEFAULT_PROPERTIES, *REFLECTOR_EMPTY_PROPERTIES, *unit_sets)
    if (props['LoadState'] != 'loaded' or props['Restart'] not in ('no', 'on-failure')
            or any(props[key] != value for key, value in REFLECTOR_DEFAULT_PROPERTIES.items())
            or any(props[key] for key in REFLECTOR_EMPTY_PROPERTIES)
            or any(set(props[key].split()) - allowed for key, allowed in unit_sets.items())):
        raise Refused('Unsupported loaded systemd lifecycle for Lighttpd reflector')
    command = f'{w.BIN} {_ini()}'
    start = r'\{ path=' + re.escape(str(w.BIN)) + r' ; argv\[\]=' + re.escape(command)
    # Both properties describe the command the manager would start, not the
    # current /proc argv. ExecStartEx also exposes privilege/argv/env prefixes.
    metadata = r' ; start_time=\[[^;{}]*\] ; stop_time=\[[^;{}]*\] ; pid=[0-9]+ ; code=[^;{}]* ; status=[^;{}]* \}'
    for key, flags in (('ExecStart', 'ignore_errors=no'), ('ExecStartEx', 'flags=')):
        if not re.fullmatch(start + ' ; ' + flags + metadata, props[key]):
            raise Refused('Loaded systemd ExecStart differs from the native Lighttpd command')
    # Ignore the live ExecStart result fields, not the loaded start contract.
    # systemd may reorder dependency lists after daemon-reload. Keep their
    # exact membership and continue comparing every scalar and the fragment.
    contract = (
        tuple(props[key] for key in ('FragmentPath', 'Restart', *REFLECTOR_DEFAULT_PROPERTIES,
                                     *REFLECTOR_EMPTY_PROPERTIES)),
        tuple(frozenset(props[key].split()) for key in unit_sets),
        _reflector_fragment(Path(props['FragmentPath']), command),
    )
    if expected is not None and contract != expected:
        raise Refused('Lighttpd reflector unit contract changed during update')
    return props, contract


def _invocation(props):
    invocation = props['InvocationID']
    if not re.fullmatch(r'[0-9a-f]{32}', invocation) or not int(invocation, 16):
        raise RuntimeError('Missing running systemd invocation identity')
    return invocation


def _other_services():
    if _unit('urf-review-web.service')['LoadState'] != 'not-found':
        raise Refused('Conflicting wizard web service in Lighttpd preset')
    return tuple((_running(props), _invocation(props)) for props in
                 (_unit(unit, 'InvocationID') for unit in OTHER_UNITS))


def _exec_ready(pid):
    proc = PROC / str(pid)
    expected_cmd = os.fsencode(w.BIN) + b'\0' + os.fsencode(_ini()) + b'\0'
    try:
        with (proc / 'cmdline').open('rb') as stream:
            cmd = stream.read(len(expected_cmd) + 1)
        return cmd == expected_cmd and os.path.samefile(proc / 'exe', w.BIN)
    except (FileNotFoundError, ProcessLookupError):
        return False


def _health_sample(pid, not_before: float = 0):
    result = json.loads(tx._read(w.STATE / 'health.json', STATE_LIMIT, 0o600))
    when = result['timestamp']
    return (type(when) in (int, float) and when >= not_before and 0 <= time.time() - when < 15
            and type(result['pid']) is int and result['pid'] == pid and result['healthy'] is True
            and result['activation_enabled'] is False and result['mode'] == 'distribution-review-monitor'
            and 'error' not in result)


def _ready(*, prior=None, not_before: float = 0):
    deadline = time.monotonic() + STARTUP_TIMEOUT if prior else None
    observed = None
    exec_seen = False
    while True:
        # Do not retry loaded-unit configuration or web/supervisor drift as
        # if it were an ordinary Type=simple fork-before-exec delay.
        m.require_no_activation()
        props, contract = _reflector_unit(prior[3] if prior else None)
        others = _other_services()
        if prior and others != prior[1]:
            raise RuntimeError('Unexpected Lighttpd or supervisor invocation change')
        if not (prior and observed is None and
                (props['ActiveState'], props['SubState']) == ('activating', 'start')):
            pid = _running(props)
            if props['Job'] not in ('', '0') and not prior:
                raise RuntimeError('Unexpected job for the running Lighttpd reflector')
            running = pid, others, _invocation(props), contract
            if prior and (prior[0] == pid or prior[2] == running[2] or
                          (observed is not None and observed != running)):
                raise RuntimeError('Unexpected Lighttpd preset process change')
            observed = running
            if _exec_ready(pid):
                exec_seen = True
                try:
                    fresh = _health_sample(pid, not_before)
                except ERRORS:
                    fresh = False
                if fresh and props['Job'] in ('', '0') and (deadline is None or time.monotonic() <= deadline):
                    return running
            elif prior is None or exec_seen:
                raise RuntimeError('Running reflector does not use the preset binary and INI')
        if deadline is None:
            raise Refused('Fresh monitor health for the running reflector is required')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('Fresh reflector exec and monitor health are required')
        time.sleep(min(1, remaining))


def _root():
    if os.geteuid() != 0 or os.getegid() != 0:
        raise Refused('Root user and group are required for the Lighttpd preset')


def adopt(tree, worker_fd, candidate, *, confirm):
    """Explicitly attest a verified local revision, without installing software.

    The trusted caller must independently authenticate the commit and its Git
    tree, and hold its updater worker flock. Never construct a Candidate from
    the running host, accept a bare revision label, or accept a user's checkout
    as proof. This requires a byte-identical sandbox rebuild and dashboard, plus
    operator confirmation of the existing /urf/ and same-origin /ws routing.
    If the rebuild does not match, do not enroll: a separately authorized and
    verified baseline install is required. Adoption cannot force or rehash it.
    """
    _root()
    if confirm != CONFIRM_ADOPTION:
        raise Refused('Explicit verified Lighttpd baseline confirmation is required')
    started = False
    try:
        os.fstat(worker_fd)
        _layout()
        if os.path.lexists(_record()):
            raise Refused('Lighttpd preset receipt already exists; refusing to overwrite it')
        sources, artifacts = _inputs(tree, candidate)
        artifacts['urfd-ng'], checker = tx.sandbox.build(sources)
        with m.locked(create=True):
            _layout()
            if os.path.lexists(_record()):
                raise Refused('Lighttpd preset receipt already exists; refusing to overwrite it')
            if _read_artifacts() != artifacts:
                raise Refused('Existing software does not match the verified Lighttpd baseline build')
            operator = _operator()
            tx.sandbox.check(checker, operator[0])
            _ready()
            if _operator() != operator or _read_artifacts() != artifacts:
                raise Refused('Lighttpd baseline changed during verification')
            _replaceable_parent(_record())
            started = True
            with tempfile.TemporaryDirectory(prefix='.lighttpd-adopt-', dir=w.STATE) as tmp:
                pending = Path(tmp) / 'pending-receipt.json'
                m.atomic(pending, _encode(candidate.sha, artifacts), 0o600)
                _publish_once(pending)
            return _sha(_installed(revision=candidate.sha)[0])
    except ERRORS as exc:
        if started:
            raise RuntimeError('Lighttpd adoption receipt publication incomplete; inspect the host') from None
        tx._raise_refusal(exc)


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_once(pending, *, on_published=None):
    # Never overwrite a receipt that appears outside the lock protocol. A
    # crash-left second link makes the receipt fail safe-file verification.
    fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        os.link(pending, _record(), follow_symlinks=False)
        pending.unlink()
        if on_published is not None:
            on_published(m._file_stamp(os.fstat(fd)))
    finally:
        os.close(fd)
    _sync(pending.parent)
    _sync(w.STATE)


def _stop(prior):
    _reflector_unit(prior[3])
    if _other_services() != prior[1]:
        raise RuntimeError('Unexpected Lighttpd or supervisor invocation change')
    m.require_no_activation()
    # Do not traverse even the allowed boot targets' transitive job graph.
    _systemctl('stop', REFLECTOR, '--job-mode=ignore-dependencies')


def _quiescent(prior):
    if _other_services() != prior[1]:
        raise RuntimeError('Unexpected Lighttpd or supervisor invocation change')
    state, _ = _reflector_unit(prior[3])
    if (state['ActiveState'], state['SubState'], state['MainPID'], state['ControlPID'],
            state['ControlGroup']) != ('inactive', 'dead', '0', '0', '') or state['Job'] not in ('', '0'):
        raise RuntimeError('Cannot confirm the Lighttpd reflector is stopped')
    m.require_no_activation()


def _verify_running(evidence):
    running, when = evidence
    if _ready(not_before=when) != running:
        raise RuntimeError('Lighttpd process evidence changed')


def _saved(backup, name):
    return backup / name.replace('/', '!')


def _backup_artifacts(backup, *, with_receipt=False):
    m.safe_parents(backup)
    info = backup.lstat()
    paths = {_saved(backup, name): (name, limit) for name, (_, _, limit) in _artifact_paths().items()}
    if with_receipt:
        paths[_saved(backup, 'receipt.json')] = ('receipt.json', STATE_LIMIT)
    if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
            or stat.S_IMODE(info.st_mode) != 0o700 or os.listxattr(backup)
            or set(backup.iterdir()) != paths.keys()):
        raise Refused('Invalid private Lighttpd backup')
    return {name: m.read_native(path, 0o600, limit, replaceable=True) for path, (name, limit) in paths.items()}


def _inventory_path(name):
    # Keep the existing backup directory a byte-for-byte software snapshot.
    return w.STATE / f'.{name}.inventory.json'


def _read_inventory(path):
    return m.read_native(path, 0o600, STATE_LIMIT, replaceable=True)


def _inventory(name, revision, candidate_receipt, artifacts, operator, *, prior_receipt=None):
    fields = {'format': 1, 'preset': PRESET, 'backup': name, 'candidate': revision,
              'candidate_receipt': candidate_receipt,
              'artifacts': {key: _sha(data) for key, data in artifacts.items()},
              'ini': _sha(operator[0]), 'health_policy': _sha(operator[1])}
    if prior_receipt is not None:
        fields['prior_receipt'] = prior_receipt
    return (json.dumps(fields, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')


def inspect_bootstrap_recovery(candidate_revision, backup_name, backup_digest):
    """Read only: prove restored baseline or return the checkpointed candidate receipt hash.

    The caller must resolve the attempt, validate its journal and authorize
    recovery. Never select a backup or reconcile from guessed IDs or revisions.
    A trusted pre-checkpoint journal supplies two Nones: 'restored' then means
    a healthy unreceipted baseline, not a match to any exact backup. A caller
    must guarantee no native mutation was possible without the checkpoint.
    """
    _root()
    if not _valid(SHA1, candidate_revision):
        raise Refused('Exact Lighttpd bootstrap recovery revision is required')
    if (backup_name is not None or backup_digest is not None) and not (
            _valid(BACKUP_NAME, backup_name) and _valid(tx.SHA256, backup_digest)):
        raise Refused('Exact Lighttpd bootstrap recovery evidence is required')
    try:
        with m.locked(create=False):
            _layout()
            if backup_name is None:
                baseline = _unreconciled()
                running = _ready()
                if _unreconciled() != baseline or _ready() != running:
                    raise Refused('Lighttpd unreceipted baseline changed during verification')
                return 'restored'
            inventory = _read_inventory(_inventory_path(backup_name))
            if _sha(inventory) != backup_digest:
                raise Refused('Lighttpd bootstrap inventory differs from the journal')
            candidate_receipt = json.loads(inventory)['candidate_receipt']
            if not _valid(tx.SHA256, candidate_receipt):
                raise Refused('Invalid candidate receipt in Lighttpd bootstrap inventory')
            original = _backup_artifacts(w.STATE / backup_name)
            installed = os.path.lexists(_record())

            def snapshot():
                return (_installed(expected=candidate_receipt, revision=candidate_revision) if installed
                        else _unreconciled())

            state = snapshot()
            if (inventory != _inventory(backup_name, candidate_revision, candidate_receipt, original, state[2])
                    or (not installed and state[1] != original)):
                raise Refused('Lighttpd bootstrap recovery bytes do not match the checkpoint')
            running = _ready()
            if snapshot() != state or _ready() != running:
                raise Refused('Lighttpd bootstrap recovery evidence changed during verification')
            return candidate_receipt if installed else 'restored'
    except ERRORS as exc:
        tx._raise_refusal(exc)


def inspect_update_recovery(revision, prior_receipt, intended_receipt, backup_basename, backup_digest):
    """Verify the exact operator-selected revision and return its installed receipt SHA-256.

    The trusted caller holds the worker flock, validates the attempt journal,
    and supplies the journaled checkpoint, not a guessed backup. Three Nones
    mean that journal proves the attempt never crossed the pre-mutation gate.
    Even then, only the exact healthy prior installation can be reconciled.
    """
    _root()
    if not (_valid(SHA1, revision) and _valid(tx.SHA256, prior_receipt)):
        raise Refused('Exact prior Lighttpd recovery receipt and selected revision are required')

    def selected(receipt):
        return _installed(expected=receipt, revision=revision)

    try:
        with m.locked(create=False):
            if intended_receipt is None and backup_basename is None and backup_digest is None:
                state = selected(prior_receipt)
                running = _ready()
                if selected(prior_receipt) != state or _ready() != running:
                    raise Refused('Lighttpd prior installation changed during verification')
                return _sha(state[0])
            if not (isinstance(backup_basename, str) and _valid(BACKUP_NAME, backup_basename)
                    and _valid(tx.SHA256, backup_digest) and _valid(tx.SHA256, intended_receipt)
                    and intended_receipt != prior_receipt):
                raise Refused('Exact Lighttpd update checkpoint is required')
            _layout()
            index = _inventory_path(backup_basename)
            inventory = _read_inventory(index)
            if _sha(inventory) != backup_digest:
                raise Refused('Lighttpd update inventory differs from the journal')
            backup = w.STATE / backup_basename
            saved = _backup_artifacts(backup, with_receipt=True)
            raw = saved['receipt.json']
            old_revision = json.loads(raw)['revision']
            candidate = json.loads(inventory)['candidate']
            if (not _valid(SHA1, old_revision) or not _valid(SHA1, candidate) or old_revision == candidate
                    or _sha(raw) != prior_receipt
                    or raw != _encode(old_revision, {name: saved[name] for name in _artifact_paths()})):
                raise Refused('Lighttpd update backup does not match the prior verified receipt')
            receipts = {old_revision: prior_receipt, candidate: intended_receipt}
            if revision not in receipts:
                raise Refused('Selected Lighttpd revision is not in the update checkpoint')
            actual = receipts[revision]
            state = selected(actual)
            if inventory != _inventory(
                    backup_basename, candidate, intended_receipt, saved, state[2], prior_receipt=prior_receipt):
                raise Refused('Lighttpd update recovery bytes do not match the checkpoint')
            running = _ready()
            if (_read_inventory(index) != inventory
                    or _backup_artifacts(backup, with_receipt=True) != saved):
                raise Refused('Lighttpd update backup changed during verification')
            if selected(actual) != state or _ready() != running:
                raise Refused('Lighttpd update recovery evidence changed during verification')
            return _sha(state[0])
    except ERRORS as exc:
        tx._raise_refusal(exc)


def _commit(previous, payload, revision, prior, *, backup_ready=None, on_prepared=None):
    raw, original, operator = previous
    snapshot = _unreconciled if raw is None else _installed
    targets = _artifact_paths() | {'receipt.json': (_record(), 0o600, STATE_LIMIT)}
    if payload.keys() != original.keys():
        raise RuntimeError('Unexpected Lighttpd update payload')
    old = original if raw is None else original | {'receipt.json': raw}
    new_raw = _encode(revision, payload)
    intended_receipt = _sha(new_raw)
    protected = targets | {'ini': (_ini(), 0o600, 1024 * 1024),
                           'policy': (w.STATE / 'health-policy.json', 0o600, STATE_LIMIT)}

    def current(name):
        path, mode, limit = protected[name]
        replaceable = name in targets
        if replaceable:
            _replaceable_parent(path)
        if name == 'receipt.json':
            try:
                path.lstat()
            except FileNotFoundError:
                return None
        with m._native_file(path, mode, replaceable=replaceable, limit=limit) as (stream, stamp):
            return stamp, m._read_bounded(stream, limit)

    expected = {name: current(name) for name in protected}
    if {name: value[1] if value is not None else None for name, value in expected.items()} != (
            original | {'receipt.json': raw, 'ini': operator[0], 'policy': operator[1]}):
        raise RuntimeError('Lighttpd installation changed before private backup')

    def verify_one(name):
        if current(name) != expected[name]:
            raise RuntimeError('Unowned Lighttpd transaction file change')

    def verify_all(*, last=None, guard=None):
        _layout()
        for name in expected:
            if name != last:
                verify_one(name)
        if guard is not None:
            guard()
        if last is not None:
            verify_one(last)
        m.require_no_activation()

    backup = Path(tempfile.mkdtemp(prefix=BACKUP_PREFIX, dir=w.STATE))

    for name, data in old.items():
        m.atomic(_saved(backup, name), data, 0o600)
    _sync(w.STATE)
    if not _valid(BACKUP_NAME, backup.name) or _backup_artifacts(backup, with_receipt=raw is not None) != old:
        raise RuntimeError('Incomplete private Lighttpd rollback backup')
    verify_all()
    if _ready() != prior:
        raise RuntimeError('Lighttpd installation changed while preparing private backup')
    if backup_ready is not None or on_prepared is not None:
        inventory = _inventory(backup.name, revision, intended_receipt, old, operator,
                               prior_receipt=_sha(raw) if raw is not None else None)
        index = _inventory_path(backup.name)
        m.atomic(index, inventory, 0o600)
        if _read_inventory(index) != inventory:
            raise RuntimeError('Incomplete private Lighttpd inventory')
        # The caller durably records this evidence before any service or managed
        # file changes. A failed checkpoint must never enter the rollback path.
        if on_prepared is not None:
            on_prepared(backup.name, _sha(inventory), intended_receipt)
        elif backup_ready is not None:
            backup_ready(backup.name, _sha(inventory))
        if (_read_inventory(index) != inventory
                or _backup_artifacts(backup, with_receipt=raw is not None) != old):
            raise RuntimeError('Lighttpd backup changed while recording checkpoint')
        verify_all()
        if _ready() != prior:
            raise RuntimeError('Lighttpd installation changed while recording checkpoint')

    written = set()
    stopped = start_requested = False

    def remember(name, data, stamp):
        expected[name] = stamp, data
        written.add(name)

    def replace(name, data, check):
        path, mode, _ = targets[name]
        _replaceable_parent(path)
        m.atomic(path, data, mode, before_replace=check,
                 on_replaced=lambda stamp: remember(name, data, stamp))

    def check_stopped(name=None):
        verify_all(last=name, guard=lambda: _quiescent(prior))

    def start():
        nonlocal start_requested
        check_stopped()
        when = time.time()
        start_requested = True
        _systemctl('start', REFLECTOR, '--job-mode=ignore-dependencies')
        return _ready(prior=prior, not_before=when), when

    try:
        _stop(prior)
        _quiescent(prior)
        stopped = True
        verify_all()
        for name, data in payload.items():
            replace(name, data, lambda: check_stopped(name))
        running = start()

        def check_receipt():
            verify_all(last='receipt.json', guard=lambda: _verify_running(running))

        if raw is None:
            with tempfile.TemporaryDirectory(prefix='.lighttpd-bootstrap-', dir=w.STATE) as tmp:
                pending = Path(tmp) / 'pending-receipt.json'
                m.atomic(pending, new_raw, 0o600)
                check_receipt()
                _publish_once(pending, on_published=lambda stamp: remember('receipt.json', new_raw, stamp))
        else:
            replace('receipt.json', new_raw, check_receipt)
        check_receipt()
        return intended_receipt
    except BaseException:
        # A completed rename is not ownership after outside drift. Check all
        # files and the stopped state before the first and every later restore.
        try:
            if not stopped:
                raise RuntimeError('Initial stop was not verified')
            if start_requested:
                _stop(prior)
            check_stopped()
            restore = {}
            for name in targets:
                if name in written and name in old:
                    data = m.read_native(_saved(backup, name), 0o600, targets[name][2], replaceable=True)
                    if data != old[name]:
                        raise RuntimeError('Lighttpd rollback backup no longer matches original bytes')
                    restore[name] = data
            for name, data in restore.items():
                replace(name, data, lambda: check_stopped(name))
            if raw is None and 'receipt.json' in written:
                check_stopped('receipt.json')
                _record().unlink()
                expected['receipt.json'] = None
                _sync(w.STATE)
            restored = start()
            _verify_running(restored)
            verify_all()
            if snapshot() != previous:
                raise RuntimeError('Lighttpd rollback state does not match baseline')
        except ERRORS:
            raise RuntimeError('Lighttpd rollback is inconclusive; inspect private backup') from None
        raise RuntimeError('Lighttpd update failed; previous software restored and verified') from None


def bootstrap(tree, worker_fd, candidate, *, confirm, backup_ready=None):
    """Install the first verified build on a supported, unreceipted Lighttpd host.

    Only the trusted explicit caller may invoke this. It must authenticate the
    approval and exact candidate against the fixed anchor, verify the operator
    confirmed that revision, approval and existing /urf/ and /ws routing, hold
    the worker flock, and persist the attempt and replay guard before calling.
    The prior software is backed up without assigning it any revision. Return
    the SHA-256 of the new receipt only after the candidate is running healthy.
    If supplied, backup_ready(basename, inventory_sha256) must durably record
    exact recovery evidence and return successfully before native mutation.
    A pre-write Refused may leave the native coordination lock file. A failed
    transaction raises RuntimeError even after verified rollback; do not retry
    automatically. A process interruption requires caller-led recovery.
    """
    _root()
    if confirm != CONFIRM_BOOTSTRAP:
        raise Refused('Explicit INSTALL VERIFIED LIGHTTPD authorization is required')
    if backup_ready is not None and not callable(backup_ready):
        raise Refused('Invalid Lighttpd bootstrap checkpoint callback')
    started = False
    try:
        os.fstat(worker_fd)
        _layout()
        _require_no_receipt()
        sources, payload = _inputs(tree, candidate)
        with m.locked(create=True):
            previous = _unreconciled()
        try:
            payload['urfd-ng'], checker = tx.sandbox.build(sources)
        except RuntimeError as exc:
            raise Refused(str(exc)) from None
        with m.locked(create=False):
            if _unreconciled() != previous:
                raise Refused('Lighttpd installation or operator data changed during build')
            _replaceable_parent(_record())
            try:
                tx.sandbox.check(checker, previous[2][0])
            except RuntimeError as exc:
                raise Refused(str(exc)) from None
            prior = _ready()
            if _unreconciled() != previous:
                raise Refused('Lighttpd installation or operator data changed during preflight')
            started = True
            return _commit(previous, payload, candidate.sha, prior, backup_ready=backup_ready)
    except ERRORS as exc:
        if started:
            raise RuntimeError(str(exc) if type(exc) is RuntimeError else
                               'Lighttpd bootstrap transaction did not complete; inspect the host') from None
        tx._raise_refusal(exc)


def apply(tree, worker_fd, candidate, expected_receipt, *, on_prepared=None):
    """Apply an already verified, forward-approved candidate under the worker flock.

    If supplied, on_prepared(backup_basename, backup_inventory_sha256,
    intended_receipt_sha256) must persist the checkpoint before returning. It
    runs with the native flock held, before the first service or managed write.
    """
    _root()
    if not _valid(tx.SHA256, expected_receipt):
        raise Refused('An enrolled Lighttpd receipt is required')
    if on_prepared is not None and not callable(on_prepared):
        raise Refused('Invalid Lighttpd update checkpoint callback')
    started = False
    try:
        os.fstat(worker_fd)
        with m.locked(create=False):
            _installed(expected_receipt)
        sources, payload = _inputs(tree, candidate)
        try:
            payload['urfd-ng'], checker = tx.sandbox.build(sources)
        except RuntimeError as exc:
            raise Refused(str(exc)) from None
        with m.locked(create=False):
            previous = _installed(expected_receipt)
            _replaceable_parent(_record())
            try:
                tx.sandbox.check(checker, previous[2][0])
            except RuntimeError as exc:
                raise Refused(str(exc)) from None
            prior = _ready()
            if _installed(expected_receipt) != previous:
                raise Refused('Lighttpd installation or operator data changed during preflight')
            started = True
            return _commit(previous, payload, candidate.sha, prior, on_prepared=on_prepared)
    except ERRORS as exc:
        if started:
            raise RuntimeError(str(exc) if type(exc) is RuntimeError else
                               'Lighttpd native transaction did not complete; inspect the host') from None
        tx._raise_refusal(exc)
