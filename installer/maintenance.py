#!/usr/bin/env python3
"""Review-only maintenance for installations made by this native wizard."""
import argparse, contextlib, fcntl, hashlib, json, os, re, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path
import wizard as w

MANIFEST=w.STATE/'install-manifest.json'
BACKUP_PREFIX = 'maintenance-backup-'
BACKUP_NAME = re.compile(BACKUP_PREFIX + r'[a-z0-9_]{8}')
INVENTORY = '.inventory.json'
MAX_INVENTORY = 64 * 1024

def operator_paths():
    return {w.DATA / 'urfd.ini': 1024 * 1024, w.STATE / 'health-policy.json': 16384}

def native_limit(path):
    if path == MANIFEST:
        return 4 * 1024 * 1024
    if path in (w.BIN, w.CHECK):
        return 32 * 1024 * 1024
    return operator_paths().get(path, 8 * 1024 * 1024)

def digest(p):
    with p.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()

def targets(dashboard=None):
    files={w.BIN:0o755,w.CHECK:0o755,w.SUP:0o755,w.STATE/'activation-engine.py':0o600,w.NGCONF:0o644}
    files.update({w.UNITDIR/u:0o644 for u in w.UNITS})
    if os.path.lexists(w.tls.HOOK): files[w.tls.HOOK]=0o755
    if dashboard is not None:
        files.update({w.WEB/name:0o644 for name in dashboard})
        return files
    for p in (w.ROOT/'source/dashboard').rglob('*'):
        if p.is_symlink(): raise RuntimeError('Dashboard source symlink')
        if p.is_file(): files[w.WEB/p.relative_to(w.ROOT/'source/dashboard')]=0o644
    return files

def safe_parents(p):
    for d in p.parents:
        s=d.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022: raise RuntimeError('Unsafe parent: '+str(d))

def safe(p, mode=None):
    safe_parents(p)
    s=p.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or s.st_mode&0o022 or (mode is not None and stat.S_IMODE(s.st_mode)!=mode): raise RuntimeError('Unsafe file: '+str(p))

def _file_stamp(info):
    # Atime can change merely by inspecting a file. The inode and ctime are
    # needed in addition to the hash to reject an unrelated identical copy.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

@contextlib.contextmanager
def _native_file(path, mode, *, replaceable=False, limit=None):
    safe_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != mode or (limit is not None and info.st_size > limit)
                or (replaceable and (info.st_gid != 0 or os.listxattr(fd)))):
            raise RuntimeError('Unsafe file in managed native transaction')
        stamp = _file_stamp(info)
        yield stream, stamp
        if _file_stamp(os.fstat(fd)) != stamp or _file_stamp(path.lstat()) != stamp:
            raise RuntimeError('Native transaction file changed while reading')

def _read_bounded(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit or len(data) != os.fstat(stream.fileno()).st_size:
        raise RuntimeError('Native transaction file changed while reading')
    return data

def read_native(path, mode, limit, *, replaceable=False):
    with _native_file(path, mode, replaceable=replaceable, limit=limit) as (stream, _):
        return _read_bounded(stream, limit)

def atomic(p,b,mode, *, before_replace=None, on_replaced=None):
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix='.'+p.name+'.')
    try:
        with os.fdopen(fd,'wb') as f:
            if on_replaced is not None:
                os.fchown(fd, 0, 0)
                if os.listxattr(fd):
                    raise RuntimeError('Unexpected attributes on native replacement')
            os.fchmod(f.fileno(),mode); f.write(b); f.flush(); os.fsync(f.fileno())
            if before_replace is not None:
                before_replace()
            os.replace(tmp,p)
            if on_replaced is not None:
                # Record the actual installed inode, not a later lookup of the
                # path. A subsequent directory-fsync failure still owns it.
                on_replaced(_file_stamp(os.fstat(fd)))
        fsync_dir(p.parent)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def manifest_bytes(hashes, files):
    data={'format':1,'files':{str(p):{'sha256':hashes[p],'mode':mode} for p,mode in files.items()}}
    return (json.dumps(data,sort_keys=True,indent=2)+'\n').encode()

def record(files=None, *, transaction=False):
    with locked() if transaction else contextlib.nullcontext():
        files=targets() if files is None else files
        content=manifest_bytes({p:digest(p) for p in files},files)
        atomic(MANIFEST,content,0o600)
        if transaction:
            fsync_dir(w.DATA)  # Persist the shared lock before it is required by recovery.
        return hashlib.sha256(content).hexdigest()

def manifest_hashes(raw_manifest, expected):
    data = json.loads(raw_manifest)
    if (not isinstance(data,dict) or data.keys()!={'format','files'} or type(data['format']) is not int
            or data['format']!=1 or not isinstance(data['files'],dict)
            or data['files'].keys()!={str(p) for p in expected}):
        raise RuntimeError('Unsupported installation manifest or changed file layout')
    hashes = {}
    for path, mode in expected.items():
        value = data['files'][str(path)]
        if (not isinstance(value, dict) or value.keys() != {'sha256', 'mode'} or value['mode'] != mode
                or not isinstance(value['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', value['sha256'])):
            raise RuntimeError('Invalid installation manifest entry')
        hashes[path] = value['sha256']
    return hashes

def verify(files=None, *, raw_manifest=None):
    safe(MANIFEST,0o600)
    expected=targets() if files is None else files
    hashes = manifest_hashes(MANIFEST.read_bytes() if raw_manifest is None else raw_manifest, expected)
    for p,mode in expected.items():
        safe(p,mode)
        if hashes[p]!=digest(p):raise RuntimeError('Installed file modified: '+str(p))
    safe(w.DATA/'urfd.ini',0o600)
    safe(w.STATE/'health-policy.json',0o600)
    return expected

SUPERVISOR_MIGRATION = 'legacy-supervisor-migration.json'

def require_no_activation():
    ini = w.DATA / 'urfd.ini'
    supervisor_journal = w.STATE / 'transaction.json'
    migration = w.STATE / SUPERVISOR_MIGRATION
    paths = [Path(str(ini) + suffix) for suffix in (
        '.activation-enabled', '.activation-request.json',
        '.activation-transaction.json', '.general-draft.json')]
    for path in (*paths, supervisor_journal, migration):
        safe_parents(path)
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise RuntimeError('Cannot confirm native activation state; refusing maintenance') from None
        if path == migration:
            raise RuntimeError('Unresolved supervisor migration; refusing maintenance')
        raise RuntimeError('Activation or saved draft present; refusing maintenance')

@contextlib.contextmanager
def locked(*, create=True):
    lock=w.DATA/'urfd.ini.transaction.lock'
    safe_parents(lock)
    flags=os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK
    fd=os.open(lock,flags|(os.O_CREAT if create else 0),0o600)
    try:
        s=os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=0o600:raise RuntimeError('Unsafe transaction lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if not os.path.samestat(s,lock.lstat()):raise RuntimeError('Native transaction lock changed')
        require_no_activation()
        yield
    finally:os.close(fd)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def snapshot(files, *, announce=True, durable=False):
    dest=Path(tempfile.mkdtemp(prefix=BACKUP_PREFIX,dir=w.STATE)); dest.chmod(0o700)
    # Configuration remains in place; a private copy of INI and health policy is retained.
    directories = {dest}
    for p in [*files, MANIFEST, *operator_paths()]:
        q=dest/str(p).lstrip('/');q.parent.mkdir(parents=True,exist_ok=True)
        if not durable:
            q.write_bytes(p.read_bytes());q.chmod(0o600)
            continue
        fd = os.open(q, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(read_native(p, files.get(p, 0o600), native_limit(p)))
            stream.flush()
            os.fsync(stream.fileno())
        for directory in q.parents:
            if directory == dest:
                break
            directories.add(directory)
    if durable:
        for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
            fsync_dir(directory)
        fsync_dir(w.STATE)
    if announce: print('Private rollback backup:',dest,flush=True)
    return dest

def _saved(backup, path):
    return backup / path.relative_to('/')

def backup_hashes(backup, files):
    # Check the complete expected tree without recursing into unknown entries
    # or reading caller-supplied paths from the inventory.
    safe_parents(backup)
    info = backup.lstat()
    if (backup.parent != w.STATE or not BACKUP_NAME.fullmatch(backup.name)
            or not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError('Invalid private native rollback directory')
    saved = {p: _saved(backup, p) for p in (*files, MANIFEST, *operator_paths())}
    children = {backup: {INVENTORY}}
    for path in saved.values():
        while path != backup:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for directory, names in children.items():
        safe_parents(directory / INVENTORY)
        with os.scandir(directory) as entries:
            remaining = names.copy()
            for entry in entries:
                if entry.name not in remaining:
                    raise RuntimeError('Unexpected private native rollback directory entry')
                remaining.remove(entry.name)
            if remaining:
                raise RuntimeError('Incomplete private native rollback directory')
    old_manifest = read_native(saved[MANIFEST], 0o600, native_limit(MANIFEST), replaceable=True)
    hashes = {p: hashlib.sha256(read_native(q, 0o600, native_limit(p), replaceable=True)).hexdigest()
              for p, q in saved.items() if p != MANIFEST}
    if manifest_hashes(old_manifest, files) != {p: hashes[p] for p in files}:
        raise RuntimeError('Saved software differs from its old native manifest')
    return hashes | {MANIFEST: hashlib.sha256(old_manifest).hexdigest()}

def inventory_bytes(basename, hashes, intended_receipt):
    inventory = {'format': 1, 'backup': basename, 'prior_receipt': hashes[MANIFEST],
                 'intended_receipt': intended_receipt,
                 'files': {str(p.relative_to('/')): value for p, value in hashes.items()}}
    return (json.dumps(inventory, sort_keys=True, separators=(',', ':')) + '\n').encode('ascii')

def restore(files,backup):
    for p,mode in {**files,MANIFEST:0o600}.items():atomic(p,(backup/str(p).lstrip('/')).read_bytes(),mode)

SYSTEMD_ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'HOME': '/'}
PROC = Path('/proc')

def service(*args):
    w.run('/usr/bin/systemctl', '--system', *args, timeout=180, env=SYSTEMD_ENV)

def _systemd_fields(unit, keys):
    output = subprocess.check_output(
        ['/usr/bin/systemctl', 'show', unit, '--system', '--all',
         *(arg for key in keys for arg in ('-p', key))], text=True, timeout=10, env=SYSTEMD_ENV)
    fields = {}
    for line in output.splitlines():
        key, sep, value = line.partition('=')
        if not sep or key in fields or key not in keys:
            raise RuntimeError('Cannot confirm managed systemd properties')
        fields[key] = value
    return fields

def require_quiescent():
    # Do not trust a successful stop command, or merely a zero main PID.
    expected = dict(LoadState='loaded', ActiveState='inactive', SubState='dead',
                    MainPID='0', ControlPID='0', ControlGroup='')
    for unit in w.UNITS:
        fields = _systemd_fields(unit, (*expected, 'Job'))
        if fields.pop('Job', None) not in ('', '0') or fields != expected:
            raise RuntimeError('Cannot confirm managed services are stopped')

def health():
    import http.client
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            sample = json.loads(read_native(w.STATE / 'health.json', 0o600, 16384))
            pid = int(_systemd_fields('urfd-ng.service', ('MainPID',))['MainPID'])
            if (pid > 1 and isinstance(sample, dict) and type(sample.get('pid')) is int and sample['pid'] == pid
                    and sample.get('healthy') is True and sample.get('activation_enabled') is False
                    and sample.get('mode') == 'distribution-review-monitor' and 'error' not in sample
                    and type(sample.get('timestamp')) in (int, float) and 0 <= time.time() - sample['timestamp'] < 15):
                # A direct loopback request, with no proxy or redirect handling.
                with contextlib.closing(http.client.HTTPConnection('127.0.0.1', 8080, timeout=5)) as conn:
                    conn.request('GET', '/')
                    response = conn.getresponse()
                    if response.status == 200 and b'js/admin.js' in response.read(1024 * 1024):
                        return
        except (OSError, RuntimeError, ValueError, KeyError, OverflowError, http.client.HTTPException,
                subprocess.SubprocessError):
            pass
        time.sleep(1)
    raise RuntimeError('Startup health check failed')

def _unit_commands(unit, argv):
    # `systemctl show ExecStart` joins argv with spaces, which is ambiguous
    # for the nginx -g argument, and can omit empty execution properties.
    # Read typed argv, flags and the empty hook arrays from the manager.
    obj = '/org/freedesktop/systemd1/unit/' + unit.replace('-', '_2d').replace('.', '_2e')
    manager = 'org.freedesktop.systemd1'
    output = subprocess.check_output(
        ['/usr/bin/busctl', '--system', '--json=short', 'get-property', manager, obj, manager + '.Service',
         'ExecStartEx', 'ExecConditionEx', 'ExecStartPreEx', 'ExecStartPostEx', 'ExecStopEx', 'ExecStopPostEx'],
        text=True, timeout=10, env=SYSTEMD_ENV)
    try:
        rows = [json.loads(line) for line in output.splitlines()]
    except (ValueError, RecursionError):
        raise RuntimeError('Cannot read loaded systemd lifecycle hooks') from None
    empty = {'type': 'a(sasasttttuii)', 'data': []}
    if (len(rows) != 6 or rows[1:] != [empty] * 5 or not isinstance(rows[0], dict)
            or rows[0].get('type') != empty['type']):
        raise RuntimeError('Unexpected loaded systemd lifecycle hooks')
    starts = rows[0].get('data')
    if (not isinstance(starts, list) or len(starts) != 1 or not isinstance(starts[0], list)
            or len(starts[0]) != 10 or starts[0][:3] != [argv[0], argv, []]):
        raise RuntimeError('Unexpected loaded systemd start command')

def _unit_layout(unit):
    commands = {'urfd-ng.service': [str(w.BIN), str(w.DATA / 'urfd.ini')],
                'urf-review-web.service': ['/usr/sbin/nginx', '-c', str(w.NGCONF), '-g', 'daemon off;'],
                'urf-config-supervisor.service': [str(w.SUP)]}
    if unit not in commands:
        raise RuntimeError('Unexpected managed systemd identity')
    # A known fragment path is not evidence of what the manager loaded. This
    # is a selected start/stop contract, not a full unit or dependency audit.
    _unit_commands(unit, commands[unit])
    expected = dict(Id=unit, LoadState='loaded', FragmentPath=str(w.UNITDIR / unit),
                    DropInPaths='', SourcePath='', NeedDaemonReload='no', Transient='no', Type='simple',
                    Restart='on-failure', KillMode='control-group', SendSIGKILL='yes',
                    DefaultDependencies='yes', RemainAfterExit='no', StopWhenUnneeded='no', DynamicUser='no',
                    FailureAction='none', SuccessAction='none', StartLimitAction='none', JobTimeoutAction='none')
    expected.update(dict.fromkeys(('OnFailure', 'OnSuccess', 'Requisite', 'RequisiteOf', 'RequiredBy',
                                   'BindsTo', 'BoundBy', 'PartOf', 'ConsistsOf', 'Upholds', 'UpheldBy',
                                   'PropagatesStopTo', 'StopPropagatedFrom', 'JoinsNamespaceOf',
                                   'Triggers', 'TriggeredBy', 'User', 'Group', 'PAMName', 'PIDFile',
                                   'RootDirectory', 'RootImage', 'RuntimeDirectory', 'StateDirectory',
                                   'CacheDirectory', 'LogsDirectory', 'ConfigurationDirectory'), ''))
    wants = {'urfd-ng.service': {'network-online.target'}, 'urf-config-supervisor.service': {'tmp.mount'}}
    allowed = {'Requires': {'sysinit.target', 'system.slice'}, 'WantedBy': {'multi-user.target'},
               'Wants': wants.get(unit, set()),
               'Conflicts': {'shutdown.target'}, 'ConflictedBy': {'shutdown.target'}}
    if unit == 'urf-config-supervisor.service':
        # PrivateTmp= adds an implicit dependency on mounts leading to /var/tmp.
        allowed['Requires'].update(('-.mount', 'var.mount', 'var-tmp.mount'))
    fields = _systemd_fields(unit, (*expected, *allowed))
    if fields.get('NeedDaemonReload') != 'no':
        raise RuntimeError('Managed systemd unit has changes or reload state cannot be confirmed')
    if (any(fields.get(key) != value for key, value in expected.items())
            or any(key not in fields or set(fields[key].split()) - values for key, values in allowed.items())):
        raise RuntimeError('Unexpected loaded systemd unit lifecycle')

def require_unit_contract():
    for unit in w.UNITS:
        _unit_layout(unit)

def baseline():
    for u in w.UNITS:
        for args in [('is-active',u),('is-enabled',u)]:
            w.run('/usr/bin/systemctl','--system',*args,capture_output=True,env=SYSTEMD_ENV)
        _unit_layout(u)
    health()

def running_identity():
    # In recovery, matching manifest bytes alone cannot distinguish a newly
    # installed executable from an older process still serving requests.
    identities = []
    for unit in w.UNITS:
        props = _systemd_fields(unit, ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID', 'InvocationID'))
        if (tuple(props.get(k) for k in ('Id', 'LoadState', 'ActiveState', 'SubState'))
                != (unit, 'loaded', 'active', 'running')):
            raise RuntimeError('Expected managed services are not running')
        pid, invocation = props.get('MainPID', ''), props.get('InvocationID', '')
        if (not re.fullmatch(r'[0-9]{1,10}', pid) or int(pid) <= 1
                or not re.fullmatch(r'[0-9a-f]{32}', invocation) or int(invocation, 16) == 0):
            raise RuntimeError('Missing managed service execution identity')
        if unit == w.UNITS[0] and not os.path.samefile(PROC / pid / 'exe', w.BIN):
            raise RuntimeError('Running reflector is not the verified installed executable')
        identities.append((pid, invocation))
    return tuple(identities)

def update_payload(src):
    mapping={w.BIN:src/'urfd',w.CHECK:src/'inicheck',w.SUP:w.ROOT/'supervisor/urf-config-supervisor.py',w.STATE/'activation-engine.py':w.ROOT/'supervisor/activation-engine.py'}
    mapping.update({p:w.ROOT/'source/dashboard'/p.relative_to(w.WEB) for p in targets() if w.WEB in p.parents})
    return {p:q.read_bytes() for p,q in mapping.items()}

def payload_paths(files):
    return {p for p in files if p in (w.BIN,w.CHECK,w.SUP,w.STATE/'activation-engine.py') or w.WEB in p.parents}

def update(files,payload):
    # Only software changes; service units, nginx settings and all operator data remain intact.
    expected=payload_paths(files)
    if set(payload)!=expected:raise RuntimeError('Unexpected update payload')
    b=snapshot(files); before=digest(w.DATA/'urfd.ini'); policy=digest(w.STATE/'health-policy.json')
    require_unit_contract()
    try:
        service('stop',*reversed(w.UNITS))
        require_quiescent()
        require_unit_contract()
        for p,data in payload.items():atomic(p,data,files[p])
        require_quiescent()
        require_unit_contract()
        service('start',*w.UNITS);health()
        if before!=digest(w.DATA/'urfd.ini') or policy!=digest(w.STATE/'health-policy.json'):raise RuntimeError('Operator data changed during maintenance')
        record()
    except BaseException:
        require_unit_contract()
        service('stop',*reversed(w.UNITS))
        require_quiescent()
        require_unit_contract()
        restore({p: files[p] for p in payload}, b)
        require_quiescent()
        require_unit_contract()
        service('start',*w.UNITS);health();print('Previous software restored; private backup retained',flush=True);raise
    print('Update passed; configuration preserved; activation disabled')

def install_approved(files, payload, original_manifest, operator, *, on_prepared):
    """Trusted native commit; caller holds the real INI flock throughout."""
    if payload.keys() != payload_paths(files):
        raise RuntimeError('Unexpected approved update payload')
    old_hashes = manifest_hashes(original_manifest, files)
    hashes = old_hashes | {p: hashlib.sha256(data).hexdigest() for p, data in payload.items()}
    resulting = manifest_bytes(hashes, files)
    receipt = hashlib.sha256(resulting).hexdigest()
    protected = {**files, **dict.fromkeys(operator, 0o600), MANIFEST: 0o600}
    original_hashes = old_hashes | {p: hashlib.sha256(data).hexdigest() for p, data in operator.items()}
    original_hashes[MANIFEST] = hashlib.sha256(original_manifest).hexdigest()
    if receipt == original_hashes[MANIFEST]:
        raise RuntimeError('Managed update would not produce a distinct installation receipt')
    replaceable = {MANIFEST, *payload}

    def current(p):
        limit = native_limit(p)
        with _native_file(p, protected[p], replaceable=p in replaceable, limit=limit) as (stream, stamp):
            return stamp, hashlib.sha256(_read_bounded(stream, limit)).hexdigest()

    def verify_current(p, wanted):
        if current(p) != wanted:
            raise RuntimeError('Native transaction file changed; refusing to replace it')

    def verify_all(expected, *, last=None):
        for p, wanted in expected.items():
            if p != last:
                verify_current(p, wanted)
        if last is not None:
            verify_current(last, expected[last])

    original = {p: current(p) for p in protected}
    if {p: info[1] for p, info in original.items()} != original_hashes:
        raise RuntimeError('Native transaction bytes changed before snapshot')
    backup = snapshot(files, announce=False, durable=True)

    inventory = inventory_bytes(backup.name, original_hashes, receipt)
    if len(inventory) > MAX_INVENTORY:
        raise RuntimeError('Oversized native rollback inventory')
    index = backup / INVENTORY
    atomic(index, inventory, 0o600)

    def verify_backup():
        if (backup_hashes(backup, files) != original_hashes
                or read_native(index, 0o600, MAX_INVENTORY, replaceable=True) != inventory):
            raise RuntimeError('Native rollback backup or inventory differs from the original')

    verify_backup()
    verify_all(original)
    require_no_activation()
    on_prepared(backup.name, hashlib.sha256(inventory).hexdigest(), receipt)

    written = {}

    def guarded_write(p, data, expected_hash, before_replace, writes):
        def record(stamp):
            writes[p] = (stamp, expected_hash)

        atomic(p, data, protected[p], before_replace=before_replace, on_replaced=record)

    def check_install(p):
        require_quiescent()
        require_no_activation()
        if not written:
            verify_all(original, last=p)
            require_unit_contract()
        else:
            verify_current(p, original[p])

    def check_start(expected):
        require_quiescent()
        require_no_activation()
        verify_all(expected)
        require_unit_contract()

    verify_backup()
    verify_all(original)
    require_no_activation()
    require_unit_contract()
    try:
        service('stop', *reversed(w.UNITS))
        check_start(original)
        for p, data in payload.items():
            guarded_write(p, data, hashes[p], lambda: check_install(p), written)
        installed = original | written
        check_start(installed)
        service('start', *w.UNITS)
        baseline()

        def check_receipt():
            require_no_activation()
            verify_all(installed)
            require_unit_contract()

        guarded_write(MANIFEST, resulting, receipt, check_receipt, written)
        require_no_activation()
        verify_all(original | written)
        return receipt
    except BaseException:
        # No restoration may begin without evidence that all units stopped.
        try:
            require_unit_contract()
            service('stop', *reversed(w.UNITS))
            require_quiescent()
            require_no_activation()
            require_unit_contract()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            raise RuntimeError('Native rollback is inconclusive; rollback preflight failed; inspect private backup') from None

        # Restore only a completed rename whose exact inode and contents are
        # still ours. Operator files and units are never restoration targets.
        restored = {}
        restore_failed = False

        def restore_one(p, owned):
            verify_current(p, owned)
            data = read_native(_saved(backup, p), 0o600, native_limit(p), replaceable=True)
            if hashlib.sha256(data).hexdigest() != original_hashes[p]:
                raise RuntimeError('Rollback snapshot no longer matches original bytes')

            def check_restore():
                require_quiescent()
                require_no_activation()
                verify_current(p, owned)
                require_unit_contract()

            guarded_write(p, data, original_hashes[p], check_restore, restored)

        for p, owned in written.items():
            try:
                restore_one(p, owned)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                restore_failed = True
        if restore_failed:
            raise RuntimeError('Native rollback is inconclusive; inspect private backup') from None

        # Do not reload units we did not write or start an unverified layout.
        previous = original | restored
        try:
            check_start(previous)
            service('start', *w.UNITS)
            baseline()
            require_no_activation()
            verify_all(previous)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            raise RuntimeError('Native rollback is inconclusive; inspect private backup') from None
        detail = 'restored and verified' if written else 'unchanged and verified'
        raise RuntimeError(f'Native update failed; previous files {detail}') from None

def uninstall(files):
    b=snapshot(files)
    require_unit_contract()
    try:
        service('disable','--now',*reversed(w.UNITS))
        require_quiescent()
        require_unit_contract()
        for p in files:p.unlink()
        service('daemon-reload')
        MANIFEST.unlink()
    except BaseException:
        require_quiescent()
        restore(files,b);service('daemon-reload')
        require_unit_contract()
        service('enable','--now',*w.UNITS);health();raise
    print('Software removed. Configuration, backups, state and directories retained. No packages removed.')

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['update','uninstall']);p.add_argument('--apply',action='store_true');a=p.parse_args()
    if not a.apply:
        print('Preview only:',a.action,'— requires an installation created by this review wizard; preserves operator data.');return
    if os.geteuid()!=0 or not Path('/run/systemd/system').is_dir():raise RuntimeError('Root on a disposable Linux VM with systemd required')
    os.umask(0o077)
    files=verify();baseline()
    if input('Type '+a.action.upper()+' REVIEW VM to continue: ').strip()!=a.action.upper()+' REVIEW VM':print('Cancelled');return
    if a.action=='update':
        with tempfile.TemporaryDirectory(prefix='urf-update-build-') as tmp:
            src=Path(tmp)/'reflector';shutil.copytree(w.ROOT/'source/reflector',src)
            shutil.copyfile(w.ROOT/'source/config/urfd.mk',src/'urfd.mk')
            w.run('/usr/bin/time','-v','make','-C',str(src),'-j1','DHT=false','CRED_SQLITE=false','CRED_MYSQL=false','CRED_PGSQL=false','urfd','inicheck',timeout=7200)
            with locked():
                files=verify();baseline();w.run(str(src/'inicheck'),'-q',str(w.DATA/'urfd.ini'),capture_output=True);update(files,update_payload(src))
    else:
        with locked():files=verify();baseline();uninstall(files)
if __name__=='__main__':
    try:main()
    except Exception as e:print('Maintenance stopped:',type(e).__name__,str(e) if isinstance(e,RuntimeError) else 'See private diagnostics; backup may be available.',file=sys.stderr);sys.exit(1)
