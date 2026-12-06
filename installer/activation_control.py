#!/usr/bin/env python3
"""Explicit activation authorization for a verified native review installation."""
import argparse
import contextlib
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
import maintenance as maint
import wizard as w

@contextlib.contextmanager
def guard():
    fd = os.open(w.DATA/'urfd.ini.transaction.lock',
                 os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC, 0o600)
    try:
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_uid != 0 or s.st_nlink != 1 or stat.S_IMODE(s.st_mode) != 0o600:
            raise RuntimeError('Unsafe transaction lock')
        fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)

def change(action):
    maint.verify()
    ini = w.DATA/'urfd.ini'
    policy_path = w.STATE/'health-policy.json'
    marker = Path(str(ini)+'.activation-enabled')
    with guard():
        maint.verify()
        for suffix in ('.activation-request.json','.activation-transaction.json'):
            if os.path.lexists(str(ini)+suffix):
                raise RuntimeError('Pending activation or recovery; do not change authorization')
        policy = json.loads(policy_path.read_text())
        if type(policy.get('activation_allowed')) is not bool:
            raise RuntimeError('Invalid activation policy')
        if os.path.lexists(marker):
            maint.safe(marker,0o600)
            if marker.read_bytes() != b'production-v1\n':
                raise RuntimeError('Invalid authorization marker')
        if action == 'enable':
            # Do not arm a previously staged change implicitly.
            if os.path.lexists(str(ini)+'.general-draft.json'):
                raise RuntimeError('Discard saved draft before enabling activation')
            for unit in w.UNITS:
                w.run('systemctl','is-active',unit,capture_output=True)
            hpath = w.STATE/'health.json'
            maint.safe(hpath,0o600)
            h = json.loads(hpath.read_text())
            pid = int(subprocess.check_output(['systemctl','show','urfd-ng.service','-p','MainPID','--value'],text=True,timeout=10))
            if pid <= 1 or h.get('pid') != pid or h.get('healthy') is not True or not 0 <= time.time()-h['timestamp'] < 15:
                raise RuntimeError('Current supervisor health not verified')
            # Policy first, marker last. A partial enable fails closed.
            policy['activation_allowed'] = True
            maint.atomic(policy_path,(json.dumps(policy,indent=2)+'\n').encode(),0o600)
            maint.atomic(marker,b'production-v1\n',0o600)
        else:
            # Marker first. A partial disable fails closed.
            if marker.exists():
                marker.unlink()
                d = os.open(marker.parent,os.O_DIRECTORY)
                try: os.fsync(d)
                finally: os.close(d)
            policy['activation_allowed'] = False
            maint.atomic(policy_path,(json.dumps(policy,indent=2)+'\n').encode(),0o600)
    print('Activation authorization '+('enabled' if action=='enable' else 'disabled')+'. No reflector restart requested.')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('action',choices=['enable','disable'])
    p.add_argument('--apply',action='store_true')
    a=p.parse_args()
    if not a.apply:
        print('Preview only: '+a.action+' activation authorization')
        return
    if os.geteuid()!=0 or not Path('/run/systemd/system').is_dir():
        raise RuntimeError('Root on native Linux with systemd required')
    os.umask(0o077)
    phrase=a.action.upper()+' ACTIVATION'
    if input('Type '+phrase+' to continue: ').strip()!=phrase:
        raise RuntimeError('Confirmation not supplied')
    change(a.action)

if __name__=='__main__':
    try: main()
    except Exception as e:
        print('Activation control stopped:',str(e) if isinstance(e,RuntimeError) else type(e).__name__,file=sys.stderr)
        sys.exit(1)
