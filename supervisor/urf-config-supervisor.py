#!/usr/bin/python3
"""Native distribution monitor and explicitly gated transaction runner.

Without arguments: the monitor loop run by urf-config-supervisor.service.
Operator commands (root):  urf-config-supervisor activation status|enable|disable
"""
import os, sys, time, json, importlib.util, socket, ipaddress, fcntl, stat, contextlib, subprocess
from pathlib import Path
os.umask(0o077)
STATE=Path('/var/lib/urf-config-supervisor')
INI=Path('/usr/local/etc/urfd-ng/urfd.ini')
spec=importlib.util.spec_from_file_location('activation_engine',STATE/'activation-engine.py')

def verify_admin(m,b,policy):
    v=m.values(b)
    def one(section,key,default=None):
        xs=v.get((section,key), [] if default is None else [default])
        if len(xs)!=1:raise RuntimeError('Missing or duplicate admin setting')
        return xs[0]
    address=one('Admin','BindingAddress','127.0.0.1');port=int(one('Admin','Port'))
    if not ipaddress.ip_address(address).is_loopback:raise RuntimeError('Admin must be private')
    def api(cmd):
        with socket.create_connection((address,port),timeout=5) as s:
            s.sendall((json.dumps(cmd)+'\n').encode())
            with s.makefile('rb') as f:return json.loads(f.readline(4*1024*1024))
    a=api({'cmd':'auth','user':one('Admin','User',''),'password':one('Admin','Password')})
    if a.get('status')!='ok' or not a.get('token'):return False
    responses={c:api({'cmd':c,'token':a['token']}) for c in ('status','bm_list','general_config_list')}
    if any(r.get('status')!='ok' for r in responses.values()):return False
    if responses['general_config_list'].get('revision')!=m.sha(b) or not m.modules_match(b,responses['general_config_list'].get('running_module_protocols')):return False
    required=policy.get('required_bridge_names')
    if not isinstance(required,list) or any(not isinstance(n,str) or not n for n in required) or len(set(required))!=len(required):raise RuntimeError('Explicit bridge health requirements needed')
    clients=responses['status'].get('mmdvm_clients',[])
    if not all(any(c.get('name')==name and c.get('connected') and not c.get('disabled') for c in clients) for name in required):return False
    return True

class ReviewOnlyError(RuntimeError):pass

class VerifiedService:
    def __init__(self,m,policy):
        self.m=m;self.policy=policy;self.base=m.ProductionService(policy)
    def preflight(self,old,new):
        self.base.preflight(old,new)
        if not verify_admin(self.m,old,self.policy):raise RuntimeError('Authenticated baseline unhealthy')
    def stop(self):self.base.stop()
    def start(self):self.base.start()
    def ready(self,b):
        def healthy():
            try:return self.m.health(b,self.policy) and verify_admin(self.m,b,self.policy)
            except (OSError,ValueError,RuntimeError):return False
        self.m.wait(healthy,120)
        time.sleep(3)
        if not healthy():raise RuntimeError('Authenticated health not sustained')

def cycle(m,ini,state,service_factory=VerifiedService):
    marker=Path(str(ini)+'.activation-enabled')
    queue=Path(str(ini)+'.activation-request.json')
    journal=Path(str(ini)+'.activation-transaction.json')
    status={'timestamp':time.time(),'mode':'distribution-review-monitor','pid':0,'healthy':False,'activation_enabled':False}
    try:
        policy=json.loads(m.private(state/'health-policy.json',65536))
        # Off by default: the installer never creates the marker. Only the operator
        # command "activation enable" creates it together with the policy flag.
        if os.path.lexists(marker):
            if m.private(marker,128)!=b'production-v1\n':raise ReviewOnlyError('Invalid activation marker')
            if policy.get('activation_allowed') is not True:raise ReviewOnlyError('Activation policy disabled')
            status.update(mode='distribution-activation',activation_enabled=True)
            if os.path.lexists(journal) or os.path.lexists(queue):
                e=m.Engine(ini,state,service_factory(m,policy))
                try:
                    if os.path.lexists(journal):e.recover()
                    elif os.path.lexists(queue):e.activate()
                finally:e.close()
        elif os.path.lexists(queue) or os.path.lexists(journal):
            raise ReviewOnlyError('Unexpected activation state; manual review required')
        b=m.private(ini);p=m.pid()
        status.update(pid=p,healthy=m.health(b,policy) and verify_admin(m,b,policy) and m.pid()==p and m.private(ini)==b)
    except Exception as exc:status['error']=type(exc).__name__
    status['timestamp']=time.time();return status

CONFIRM='ENABLE RESTART ACTIVATION'
MARKER_BYTES=b'production-v1\n'

def _paths(ini):
    return {k:Path(str(ini)+s) for k,s in (('marker','.activation-enabled'),('queue','.activation-request.json'),
            ('journal','.activation-transaction.json'),('draft','.general-draft.json'),('history','.activation-history.json'))}

@contextlib.contextmanager
def _locks(ini,state):
    """Both locks used by the engine and the C++ admin API; never wait for them."""
    fds=[]
    try:
        for p in (state/'transaction.lock',Path(str(ini)+'.transaction.lock')):
            fd=os.open(p,os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK,0o600);fds.append(fd)
            s=os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=0o600:raise RuntimeError('Unsafe lock: '+str(p))
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise RuntimeError('Configuration transaction in progress; retry shortly') from None
        yield
    finally:
        for fd in fds:os.close(fd)

def _health(state):
    try:h=json.loads((state/'health.json').read_text())
    except (OSError,ValueError):return {}
    return h if 0<=time.time()-h.get('timestamp',0)<20 else {}

def _await(state,enabled,timeout=60):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        h=_health(state)
        if h.get('healthy') is True and h.get('activation_enabled') is enabled:return True
        time.sleep(1)
    return False

def activation(m,action,ini=INI,state=STATE,confirm=input,out=print):
    """Operator switch for restart activation. Returns a process exit code."""
    p=_paths(ini);policy_path=state/'health-policy.json'
    policy=json.loads(m.private(policy_path,65536))
    armed=os.path.lexists(p['marker'])
    if action=='status':
        hist=json.loads(m.private(p['history'])) if os.path.lexists(p['history']) else []
        h=_health(state)
        out('Restart activation:','ENABLED' if armed and policy.get('activation_allowed') is True else 'disabled')
        out('Marker present:',armed,'| policy activation_allowed:',policy.get('activation_allowed') is True)
        out('Queued request:',os.path.lexists(p['queue']),'| recovery journal:',os.path.lexists(p['journal']),'| saved draft:',os.path.lexists(p['draft']))
        out('Monitor healthy:',h.get('healthy') is True,'| monitor sees activation enabled:',h.get('activation_enabled') is True)
        if hist:out('Last activation:',hist[-1].get('result'),hist[-1].get('timestamp',''))
        return 0
    if os.geteuid()!=0:raise RuntimeError('Run as root')
    for unit in ('urfd-ng.service','urf-config-supervisor.service'):
        if subprocess.run(['systemctl','is-active','--quiet',unit],timeout=10).returncode:raise RuntimeError(unit+' is not active')
    with _locks(ini,state):
        if os.path.lexists(p['queue']) or os.path.lexists(p['journal']):raise RuntimeError('Activation request or recovery journal present; wait for it to finish')
        if action=='enable':
            if armed and policy.get('activation_allowed') is True:out('Already enabled');return 0
            h=_health(state)
            if h.get('healthy') is not True:raise RuntimeError('Monitor does not report a healthy reflector; fix that first')
            if not isinstance(policy.get('required_bridge_names'),list) or not isinstance(policy.get('required_transcoder_sessions'),int):raise RuntimeError('Health policy incomplete')
            out('This allows authenticated dashboard admins to queue controlled restarts for module')
            out('membership and M17 port changes. Each restart disconnects all users; failed health')
            out('checks roll back automatically. Updates and uninstall require disabling it first.')
            if confirm('Type '+CONFIRM+' to continue: ').strip()!=CONFIRM:out('Cancelled');return 1
            policy['activation_allowed']=True;m.dump(policy_path,policy)
            m.atomic(p['marker'],MARKER_BYTES)
        elif action=='disable':
            if not armed and policy.get('activation_allowed') is not True:out('Already disabled');return 0
            m.remove(p['marker'])
            policy['activation_allowed']=False;m.dump(policy_path,policy)
        else:raise RuntimeError('Unknown action')
    enabled=action=='enable'
    if not _await(state,enabled):
        if enabled:
            with _locks(ini,state):
                m.remove(p['marker']);policy['activation_allowed']=False;m.dump(policy_path,policy)
            raise RuntimeError('Monitor did not confirm healthy enabled state; activation disabled again')
        raise RuntimeError('Monitor did not confirm disabled state; check: urf-config-supervisor activation status')
    out('Restart activation','ENABLED' if enabled else 'disabled','(confirmed by monitor)')
    return 0

def main():
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    args=sys.argv[1:]
    if args:
        if len(args)!=2 or args[0]!='activation' or args[1] not in ('status','enable','disable'):
            print('Usage: urf-config-supervisor activation status|enable|disable',file=sys.stderr);sys.exit(2)
        try:sys.exit(activation(m,args[1]))
        except RuntimeError as e:print('Refused:',e,file=sys.stderr);sys.exit(1)
    while True:
        m.dump(STATE/'health.json',cycle(m,INI,STATE));time.sleep(5)
if __name__=='__main__':main()
