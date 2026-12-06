#!/usr/bin/env python3
"""Review-only maintenance for installations made by this native wizard."""
import argparse, contextlib, fcntl, hashlib, json, os, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path
import wizard as w

MANIFEST=w.STATE/'install-manifest.json'

def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def targets():
    files={w.BIN:0o755,w.CHECK:0o755,w.SUP:0o755,w.STATE/'activation-engine.py':0o600,w.NGCONF:0o644}
    files.update({w.UNITDIR/u:0o644 for u in w.UNITS})
    if os.path.lexists(w.tls.HOOK): files[w.tls.HOOK]=0o755
    for p in (w.ROOT/'source/dashboard').rglob('*'):
        if p.is_symlink(): raise RuntimeError('Dashboard source symlink')
        if p.is_file(): files[w.WEB/p.relative_to(w.ROOT/'source/dashboard')]=0o644
    return files

def safe(p, mode=None):
    for d in p.parents:
        s=d.lstat()
        if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022: raise RuntimeError('Unsafe parent: '+str(d))
    s=p.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or s.st_mode&0o022 or (mode is not None and stat.S_IMODE(s.st_mode)!=mode): raise RuntimeError('Unsafe file: '+str(p))

def atomic(p,b,mode):
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix='.'+p.name+'.')
    try:
        with os.fdopen(fd,'wb') as f:
            os.fchmod(f.fileno(),mode); f.write(b); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,p)
        d=os.open(p.parent,os.O_DIRECTORY)
        try:os.fsync(d)
        finally:os.close(d)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)

def record():
    data={'format':1,'files':{str(p):{'sha256':digest(p),'mode':mode} for p,mode in targets().items()}}
    atomic(MANIFEST,(json.dumps(data,sort_keys=True,indent=2)+'\n').encode(),0o600)

def verify():
    safe(MANIFEST,0o600); data=json.loads(MANIFEST.read_text())
    expected=targets()
    if data.get('format')!=1 or set(data.get('files',{}))!={str(p) for p in expected}:raise RuntimeError('Unsupported installation manifest or changed file layout')
    for p,mode in expected.items():
        safe(p,mode)
        if data['files'][str(p)]!={'sha256':digest(p),'mode':mode}:raise RuntimeError('Installed file modified: '+str(p))
    safe(w.DATA/'urfd.ini',0o600)
    safe(w.STATE/'health-policy.json',0o600)
    return expected

@contextlib.contextmanager
def locked():
    lock=w.DATA/'urfd.ini.transaction.lock'
    fd=os.open(lock,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    try:
        s=os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=0o600:raise RuntimeError('Unsafe transaction lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for suffix in ('.activation-enabled','.activation-request.json','.activation-transaction.json','.general-draft.json'):
            if os.path.lexists(str(w.DATA/'urfd.ini')+suffix):
                raise RuntimeError('Restart activation enabled, queued, recovering, or a saved draft exists. '
                                   'Discard drafts and run: urf-config-supervisor activation disable (re-enable afterwards)')
        yield
    finally:os.close(fd)

def snapshot(files):
    dest=Path(tempfile.mkdtemp(prefix='maintenance-backup-',dir=w.STATE)); dest.chmod(0o700)
    # Configuration remains in place; a private copy of INI and health policy is retained.
    for p in [*files,MANIFEST,w.DATA/'urfd.ini',w.STATE/'health-policy.json']:
        q=dest/str(p).lstrip('/');q.parent.mkdir(parents=True,exist_ok=True);q.write_bytes(p.read_bytes());q.chmod(0o600)
    print('Private rollback backup:',dest,flush=True)
    return dest

def restore(files,backup):
    for p,mode in {**files,MANIFEST:0o600}.items():atomic(p,(backup/str(p).lstrip('/')).read_bytes(),mode)

def service(*args):w.run('systemctl',*args,timeout=180)
def health():
    deadline=time.monotonic()+90
    import urllib.request
    while time.monotonic()<deadline:
        try:
            h=json.loads((w.STATE/'health.json').read_text());pid=int(subprocess.check_output(['systemctl','show','urfd-ng.service','-p','MainPID','--value'],text=True,timeout=5))
            if pid>1 and h.get('pid')==pid and h.get('healthy') and not h.get('activation_enabled') and 0<=time.time()-h['timestamp']<15:
                with urllib.request.urlopen('http://127.0.0.1:8080/',timeout=5) as r:
                    if r.status==200 and b'js/admin.js' in r.read():return
        except (OSError,ValueError,KeyError,subprocess.SubprocessError):pass
        time.sleep(1)
    raise RuntimeError('Startup health check failed')

def baseline():
    for u in w.UNITS:
        for args in [('is-active',u),('is-enabled',u)]:
            w.run('systemctl',*args,capture_output=True)
        r=subprocess.check_output(['systemctl','show',u,'-p','FragmentPath','--value'],text=True,timeout=10).strip()
        if r!=str(w.UNITDIR/u):raise RuntimeError('Unexpected systemd unit path')
        if subprocess.check_output(['systemctl','show',u,'-p','DropInPaths','--value'],text=True,timeout=10).strip():raise RuntimeError('Unexpected unit overrides')
    health()

def update_payload(src):
    mapping={w.BIN:src/'urfd',w.CHECK:src/'inicheck',w.SUP:w.ROOT/'supervisor/urf-config-supervisor.py',w.STATE/'activation-engine.py':w.ROOT/'supervisor/activation-engine.py'}
    mapping.update({p:w.ROOT/'source/dashboard'/p.relative_to(w.WEB) for p in targets() if w.WEB in p.parents})
    return {p:q.read_bytes() for p,q in mapping.items()}

def update(files,payload):
    # Only software changes; service units, nginx settings and all operator data remain intact.
    expected={p for p in files if p in (w.BIN,w.CHECK,w.SUP,w.STATE/'activation-engine.py') or w.WEB in p.parents}
    if set(payload)!=expected:raise RuntimeError('Unexpected update payload')
    b=snapshot(files); before=digest(w.DATA/'urfd.ini'); policy=digest(w.STATE/'health-policy.json')
    try:
        service('stop',*reversed(w.UNITS))
        for p,data in payload.items():atomic(p,data,files[p])
        service('start',*w.UNITS);health()
        if before!=digest(w.DATA/'urfd.ini') or policy!=digest(w.STATE/'health-policy.json'):raise RuntimeError('Operator data changed during maintenance')
        record()
    except BaseException:
        service('stop',*reversed(w.UNITS));restore(files,b);service('start',*w.UNITS);health();print('Previous software restored; private backup retained',flush=True);raise
    print('Update passed; configuration preserved; activation disabled')

def uninstall(files):
    b=snapshot(files)
    try:
        service('disable','--now',*reversed(w.UNITS))
        for p in files:p.unlink()
        service('daemon-reload')
        MANIFEST.unlink()
    except BaseException:
        restore(files,b);service('daemon-reload');service('enable','--now',*w.UNITS);health();raise
    print('Software removed. Configuration, backups, state and directories retained. No packages removed.')

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['update','uninstall']);p.add_argument('--apply',action='store_true');a=p.parse_args()
    if not a.apply:
        print('Preview only:',a.action,'— requires an installation created by this review wizard; preserves operator data.');return
    if os.geteuid()!=0 or not Path('/run/systemd/system').is_dir():raise RuntimeError('Root on a disposable Linux VM with systemd required')
    os.umask(0o077)
    if os.path.lexists(str(w.DATA/'urfd.ini')+'.activation-enabled'):
        raise RuntimeError('Restart activation is enabled. Run: urf-config-supervisor activation disable (re-enable afterwards)')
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
