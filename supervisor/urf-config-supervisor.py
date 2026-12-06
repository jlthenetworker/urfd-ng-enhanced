#!/usr/bin/python3
"""Native distribution monitor and explicitly gated transaction runner."""
import os, time, json, importlib.util, socket, ipaddress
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
        # Neither the installer nor this runner creates the marker. The C++ review
        # gate remains closed until a separate native integration test is approved.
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

def main():
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    while True:
        m.dump(STATE/'health.json',cycle(m,INI,STATE));time.sleep(5)
if __name__=='__main__':main()
