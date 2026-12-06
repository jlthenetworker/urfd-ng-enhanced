"""Native maintenance recovery acceptance. Never execute on an operator host."""
import os
import sys
import subprocess
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
import maintenance as m
import wizard as w

def require(value,message):
    if not value: raise RuntimeError(message)

def main():
    require(os.geteuid()==0 and os.environ.get('GITHUB_ACTIONS')=='true' and
            os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted','Disposable hosted runner only')
    ini=w.DATA/'urfd.ini'
    policy=w.STATE/'health-policy.json'
    original=ini.read_bytes()
    original_policy=policy.read_bytes()
    require(b'Callsign = URF999\n' in original and b'IPv4Binding = 127.0.0.1\n' in original,
            'Unexpected reflector fixture')
    with m.locked():
        files=m.verify()
        m.baseline()
        before={p:m.digest(p) for p in files}
        manifest=m.MANIFEST.read_bytes()
        backups=set(w.STATE.glob('maintenance-backup-*'))
        expected={p for p in files if p in (w.BIN,w.CHECK,w.SUP,w.STATE/'activation-engine.py') or w.WEB in p.parents}
        payload={p:p.read_bytes() for p in expected}
        # This is an otherwise valid candidate with a broken dashboard entry point.
        # The real maintenance health check must reject it, not a mocked function.
        index=w.WEB/'index.html'
        require(index in payload,'Dashboard entry point missing')
        payload[index]=b'<!doctype html><title>Deliberately broken CI dashboard</title>\n'
        try:
            m.update(files,payload)
        except RuntimeError as e:
            require(str(e)=='Startup health check failed','Unexpected failure: '+str(e))
        else:
            raise RuntimeError('Broken candidate was accepted')
        require(m.verify()==files,'Manifest verification failed after rollback')
        require(all(m.digest(p)==digest for p,digest in before.items()),'Software rollback mismatch')
        require(m.MANIFEST.read_bytes()==manifest,'Manifest not restored exactly')
        require(ini.read_bytes()==original and policy.read_bytes()==original_policy,'Operator data changed')
        new=set(w.STATE.glob('maintenance-backup-*'))-backups
        require(len(new)==1,'Expected one retained rollback backup')
        backup=new.pop()
        require(backup.stat().st_mode & 0o777==0o700,'Backup directory not private')
        require((backup/str(ini).lstrip('/')).read_bytes()==original,'Backup INI mismatch')
        m.baseline()
    print('[PASS] Real update health failure, automatic software rollback, restored manifest, healthy services and unchanged operator data',flush=True)

if __name__=='__main__':main()
