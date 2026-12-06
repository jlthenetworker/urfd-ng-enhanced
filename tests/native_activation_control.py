"""Native operator authorization acceptance; never run on production."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
INI=Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE=Path('/var/lib/urf-config-supervisor')
POLICY=STATE/'health-policy.json'
MARKER=Path(str(INI)+'.activation-enabled')
DRAFT=Path(str(INI)+'.general-draft.json')
QUEUE=Path(str(INI)+'.activation-request.json')
JOURNAL=Path(str(INI)+'.activation-transaction.json')

def require(condition,message):
    if not condition: raise RuntimeError(message)

def control(action, expected=True, confirm=None, apply=True):
    args=[sys.executable,str(ROOT/'installer/activation_control.py'),action]
    if apply: args.append('--apply')
    p=subprocess.run(args,input=(confirm or action.upper()+' ACTIVATION')+'\n',
                     text=True,capture_output=True,timeout=30)
    require((p.returncode==0)==expected,'Unexpected control result: '+p.stdout+p.stderr)

def pid():
    return int(subprocess.check_output(['systemctl','show','urfd-ng.service','-p','MainPID','--value'],text=True))

def wait_health(enabled):
    end=time.monotonic()+45
    while time.monotonic()<end:
        try:
            h=json.loads((STATE/'health.json').read_text())
            if h.get('healthy') is True and h.get('activation_enabled') is enabled and h.get('pid')==pid() and 0<=time.time()-h['timestamp']<15:
                return
        except (OSError,ValueError,KeyError): pass
        time.sleep(.5)
    raise RuntimeError('Supervisor did not report expected authorization health')

def main():
    require(os.geteuid()==0 and os.environ.get('GITHUB_ACTIONS')=='true' and
            os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted','Hosted disposable CI only')
    original=INI.read_bytes()
    require(b'Callsign = URF999\n' in original and b'IPv4Binding = 127.0.0.1\n' in original,
            'Unexpected reflector fixture')
    require(not any(os.path.lexists(p) for p in (MARKER,DRAFT,QUEUE,JOURNAL)), 'Unexpected activation state')
    require(json.loads(POLICY.read_text())['activation_allowed'] is False,'Default authorization changed')
    old_pid=pid()
    wait_health(False)
    control('enable',apply=False)
    control('enable',expected=False,confirm='WRONG')
    require(not MARKER.exists() and json.loads(POLICY.read_text())['activation_allowed'] is False,'Preview or cancelled command changed authorization')
    DRAFT.touch(mode=0o600)
    try: control('enable',expected=False)
    finally: DRAFT.unlink()
    require(not MARKER.exists(),'Existing draft armed activation')
    try:
        control('enable')
        wait_health(True)
        require(MARKER.read_bytes()==b'production-v1\n' and MARKER.stat().st_mode & 0o777==0o600,'Unsafe marker')
        require(json.loads(POLICY.read_text())['activation_allowed'] is True,'Policy not enabled')
        # Hold the shared transaction lock; authorization must not change.
        import fcntl
        with Path(str(INI)+'.transaction.lock').open('rb') as fd:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            control('disable',expected=False)
            require(MARKER.exists(),'Concurrent disable succeeded')
    finally:
        control('disable')
    wait_health(False)
    require(not MARKER.exists() and json.loads(POLICY.read_text())['activation_allowed'] is False,'Disable incomplete')
    require(INI.read_bytes()==original and pid()==old_pid,'Authorization changed INI or restarted reflector')
    print('[PASS] Native operator preview, confirmation, draft refusal, enable, lock contention, disable and unchanged INI/PID',flush=True)

if __name__=='__main__': main()
