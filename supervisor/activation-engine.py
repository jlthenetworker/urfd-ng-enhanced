#!/usr/bin/env python3
"""Enhanced configuration transaction engine; native distribution review snapshot."""
import os, sys, json, time, re, stat, socket, subprocess as sp, tempfile, shutil, hashlib, fcntl
from pathlib import Path
os.umask(0o077)
INI=Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE=Path('/var/lib/urf-config-supervisor')
# These are proposed standard native installation paths, not operator settings.
def sha(b):return hashlib.sha256(b).hexdigest()
def out(*a):return sp.check_output(a,text=True,timeout=30).strip()
def pid():return int(out('systemctl','show','urfd-ng.service','-p','MainPID','--value'))
def syncdir(p):
    fd=os.open(p,os.O_DIRECTORY)
    try:os.fsync(fd)
    finally:os.close(fd)
def atomic(p,b):
    fd,tmp=tempfile.mkstemp(dir=p.parent,prefix='.'+p.name+'.')
    try:
        with os.fdopen(fd,'wb') as f:f.write(b);f.flush();os.fsync(f.fileno())
        os.replace(tmp,p);syncdir(p.parent)
    finally:
        if os.path.exists(tmp):os.unlink(tmp)
def remove(p):p.unlink(missing_ok=True);syncdir(p.parent)
def dump(p,v):atomic(p,(json.dumps(v,sort_keys=True)+'\n').encode())
def private(p,limit=1048576):
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        s=os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_nlink!=1 or s.st_mode&0o077 or s.st_size>limit:raise RuntimeError('Unsafe private file')
        b=f.read(limit+1)
        if len(b)>limit:raise RuntimeError('Oversized private file')
        return b
def wait(fn,timeout=90):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if fn():return
        time.sleep(.5)
    raise RuntimeError('Health timeout')
def portof(b):
    section='';ports=[]
    for line in b.decode().splitlines():
        m=re.fullmatch(r'\s*\[([^\]]+)\]\s*(?:#.*)?',line)
        if m:section=m.group(1)
        if section=='M17':
            m=re.fullmatch(r'\s*Port\s*=\s*([0-9]+)\s*(?:[#;].*)?',line)
            if m:ports.append(int(m.group(1)))
    if len(ports)!=1:raise RuntimeError('Missing or duplicate M17 port')
    return ports[0]
# Only fields with a concrete runtime health check are admitted here.
PORT_SECTIONS={'M17','YSF','P25','NXDN','URF','DCS','DExtra','DPlus','DMRPlus','MMDVM'}
def allowed(section,key,value):
    return section=='M17' and key=='Port' and isinstance(value,str) and bool(re.fullmatch('[0-9]{1,5}',value)) and 1024<=int(value)<=65535

def values(b):
    section=''; result={}
    for line in b.decode().splitlines():
        m=re.fullmatch(r'\s*\[([^\]]+)\]\s*(?:[#;].*)?',line)
        if m:section=m[1];continue
        m=re.fullmatch(r'\s*([^=#;]+?)\s*=\s*([^#;]*?)\s*(?:[#;].*)?',line)
        if m:result.setdefault((section,m[1].strip()),[]).append(m[2].strip())
    return result

def render_membership(original,d):
    changes=d['changes']
    if len(changes)!=1:raise RuntimeError('Stage membership separately')
    c=changes[0];requested=c.get('value')
    if not isinstance(requested,str) or not re.fullmatch('[A-Z]{1,26}',requested) or len(set(requested))!=len(requested):raise RuntimeError('Invalid membership')
    old=values(original).get(('Modules','Modules'),[])
    if len(old)!=1 or not re.fullmatch('[A-Z]{1,26}',old[0]):raise RuntimeError('Invalid original membership')
    additions=[x for x in requested if x not in old[0]];removed=[x for x in old[0] if x not in requested]
    if (not additions and not removed) or (additions and removed):raise RuntimeError('Stage additions and removals separately')
    group='';sections=hits=0;lines=[]
    for row in original.decode().splitlines(keepends=True):
        text=row.strip(' \t\r\n')
        if text.startswith('[') and ']' in text:
            group=text[1:text.index(']')].strip(' \t\r\n')
            lines.append(row)
            if group=='Modules':
                sections+=1
                if additions:
                    if not row.endswith('\n'):lines.append('\n')
                    lines.extend('Description'+x+' = Module '+x+'\nProtocols'+x+' = M17\n' for x in additions)
            continue
        if group=='Modules' and text and text[0] not in '#;' and '=' in row:
            eq=row.index('=');key=row[:eq].strip(' \t\r\n')
            if any(key in ('Description'+x,'Protocols'+x,'TG'+x) for x in additions):raise RuntimeError('Dormant module settings')
            if any(key in ('Description'+x,'Protocols'+x) for x in removed):continue
            if key=='Modules':
                hits+=1;begin=eq+1
                while begin<len(row) and row[begin] in ' \t':begin+=1
                finish=row.find('#',begin)
                if finish<0:finish=len(row)
                while finish>begin and row[finish-1] in ' \t\r\n':finish-=1
                row=row[:begin]+requested+row[finish:]
        lines.append(row)
    if sections!=1 or hits!=1:raise RuntimeError('Ambiguous membership')
    updated=''.join(lines).encode()
    if d.get('candidate_revision')!=sha(updated):raise RuntimeError('Module candidate differs from validated bytes')
    return updated,portof(original),portof(updated)

def render(original,payload):
    d=json.loads(payload);changes=d.get('changes')
    if d.get('revision')!=sha(original) or d.get('restart_required') is not True or not isinstance(changes,list) or not 1<=len(changes)<=12:raise RuntimeError('Stale or unsupported draft')
    if any(c.get("section")=="Modules" and c.get("key")=="Modules" for c in changes):
        return render_membership(original,d)
    edits={};before=values(original)
    for c in changes:
        k=(c.get('section'),c.get('key'));v=c.get('value')
        if not allowed(*k,v) or k in edits or len(before.get(k,[]))!=1:raise RuntimeError('Unsupported, missing or duplicate setting')
        edits[k]=v
    if all(before[k][0]==v for k,v in edits.items()):raise RuntimeError('No actual change')
    section='';hits={};lines=[]
    for line in original.decode().splitlines(keepends=True):
        raw=line.rstrip('\r\n');ending=line[len(raw):]
        m=re.fullmatch(r'\s*\[([^\]]+)\]\s*(?:[#;].*)?',raw)
        if m:section=m[1]
        m=re.fullmatch(r'(\s*([^=#;]+?)\s*=\s*)([^#;]*?)(\s*(?:[#;].*)?)',raw)
        if m and (section,m[2].strip()) in edits:
            k=(section,m[2].strip());hits[k]=hits.get(k,0)+1;line=m[1]+edits[k]+m[4]+ending
        lines.append(line)
    if any(hits.get(k)!=1 for k in edits):raise RuntimeError('Missing or duplicate target')
    updated=''.join(lines).encode()
    # The native C++ stage records the SHA256 of its own validated candidate.
    # Refuse if this independent renderer does not reproduce identical bytes.
    if d.get('candidate_revision')!=sha(updated):raise RuntimeError('Candidate differs from natively validated bytes')
    return updated,portof(original),portof(updated)


def endpoints(b):
    """Initial native IPv4 health model. Unknown topology fails closed."""
    import ipaddress
    v=values(b)
    def one(section,key,default=None):
        x=v.get((section,key), [] if default is None else [default])
        if len(x)!=1:raise RuntimeError('Missing or duplicate health setting: '+section+'/'+key)
        return x[0]
    def enabled(section,default='false'):
        val=one(section,'Enable',default).lower()
        if val not in ('true','false'):raise RuntimeError('Explicit true/false required for health policy')
        return val=='true'
    def addr(value):return str(ipaddress.IPv4Address(value))
    def port(section,key='Port',default=None,zero=False):
        n=int(one(section,key,default))
        if not (0 if zero else 1)<=n<=65535:raise RuntimeError('Invalid health port')
        return n
    if one('IP Addresses','IPv6Binding',''):raise RuntimeError('IPv6 health checks not implemented in review snapshot')
    bind=addr(one('IP Addresses','IPv4Binding'))
    if not enabled('Admin') or not enabled('WebSocket','true'):raise RuntimeError('Admin and WebSocket required for enhanced portal')
    admin=addr(one('Admin','BindingAddress','127.0.0.1'))
    ws=addr(one('WebSocket','BindingAddress','127.0.0.1'))
    if not ipaddress.ip_address(admin).is_loopback or not ipaddress.ip_address(ws).is_loopback:raise RuntimeError('Admin and WebSocket must bind to loopback')
    expected={('tcp',admin+':'+str(port('Admin'))),('tcp',ws+':'+str(port('WebSocket',default='10102')))}
    for section in PORT_SECTIONS:
        # P25/NXDN default to port presence in Configure.cpp; MMDVM is opt-in.
        default='false' if section=='MMDVM' or (section in ('P25','NXDN') and (section,'Port') not in v) else 'true'
        if enabled(section,default):expected.add(('udp',bind+':'+str(port(section))))
    if enabled('XLXPeer'):expected.add(('udp',bind+':'+str(port('XLXPeer'))))
    if enabled('USRP'):expected.add(('udp',bind+':'+str(port('USRP','RxPort'))))
    if enabled('SVXServer') or enabled('G3') or enabled('OpenBridge') or enabled('SvxReflector'):
        raise RuntimeError('Additional protocol health checks not implemented in review snapshot')
    tcport=port('Transcoder',zero=True)
    local=None
    if tcport:
        local=addr(one('Transcoder','BindingAddress'))+':'+str(tcport)
        expected.add(('tcp',local))
    return expected,local

def required_tc_sessions(b,policy):
    v=values(b); ports=v.get(('Transcoder','Port'),[])
    if len(ports)!=1:raise RuntimeError('Missing or duplicate transcoder port')
    count=policy.get('required_transcoder_sessions')
    if type(count) is not int or not 0<=count<=26:raise RuntimeError('Explicit transcoder health requirement needed')
    if int(ports[0])==0 and count!=0:raise RuntimeError('Transcoder disabled but sessions required')
    if int(ports[0])!=0 and count==0:raise RuntimeError('Enabled transcoder needs an explicit positive session requirement')
    return count

def health(b,policy=None):
    if policy is None:raise RuntimeError('Installation-specific health policy required')
    expected,local=endpoints(b); count=required_tc_sessions(b,policy)
    p=pid()
    if p<2 or out('systemctl','is-active','urfd-ng.service')!='active':return False
    if os.readlink('/proc/'+str(p)+'/exe')!='/usr/local/bin/urfd-ng':return False
    listing=[l.split() for l in out('ss','-H','-lntup').splitlines() if f'pid={p},' in l]
    actual={(l[0],l[4]) for l in listing if len(l)>4}
    connections=[l.split() for l in out('ss','-H','-tnp','state','established').splitlines() if f'pid={p},' in l]
    connected=sum(len(l)>3 and l[2]==local for l in connections) if local else 0
    # No additional TCP listeners may appear on the reflector process.
    # UDP may include ephemeral outbound sockets, so do not require exact UDP equality.
    tcp_actual={ep for ep in actual if ep[0]=="tcp"}
    tcp_expected={ep for ep in expected if ep[0]=="tcp"}
    return expected<=actual and tcp_actual==tcp_expected and connected>=count and pid()==p

def transaction_guard(method):
    def guarded(self, *args, **kwargs):
        if self._transaction_held:
            return method(self, *args, **kwargs)
        fd=os.open(str(self.ini)+'.transaction.lock',os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        try:
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or st.st_mode&0o077 or st.st_nlink!=1:
                raise RuntimeError('Unsafe transaction lock')
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self._transaction_held=True
            try:return method(self,*args,**kwargs)
            finally:self._transaction_held=False
        finally:os.close(fd)
    return guarded

class Engine:
    """Transaction engine with injected service operations; no automatic arming."""
    def __init__(self,ini,state,service):
        self.ini=ini;self.state=state;self.service=service
        self.draft=Path(str(ini)+'.general-draft.json');self.queue=Path(str(ini)+'.activation-request.json');self.history=Path(str(ini)+'.activation-history.json')
        self._transaction_held=False;self.journal=Path(str(ini)+'.activation-transaction.json');self.backups=state/'rollback';self.backups.mkdir(mode=0o700,exist_ok=True)
        fd=os.open(state/'transaction.lock',os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        try:
            st=os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or st.st_nlink!=1 or stat.S_IMODE(st.st_mode)!=0o600:
                raise RuntimeError('Unsafe supervisor lock')
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.lock=os.fdopen(fd,'rb')
        except BaseException:
            os.close(fd);raise
    def close(self):self.lock.close()
    def finish(self,tx,result):
        h=json.loads(private(self.history,65536)) if self.history.exists() else []
        if not any(x['transaction']==tx['id'] for x in h):
            h.append({'transaction':tx['id'],'result':result,'port':tx['new_port'] if result=='ACTIVATED' else tx['old_port'],'timestamp':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())});dump(self.history,h[-20:])
        if result=='ACTIVATED' and self.draft.exists() and sha(private(self.draft,65536))==tx['draft_hash']:remove(self.draft)
        if self.queue.exists() and sha(private(self.queue,65536))==tx['queue_hash']:remove(self.queue)
        remove(self.journal)
    @transaction_guard
    def recover(self):
        tx=json.loads(private(self.journal,65536));bid=tx['id']
        if not re.fullmatch('[0-9]+',bid):raise RuntimeError('Unsafe transaction ID')
        old=private(self.backups/(bid+'.ini'))
        if sha(old)!=tx['old_hash']:raise RuntimeError('Backup mismatch')
        current=private(self.ini)
        if tx['phase']=='committed':
            if sha(current)!=tx['new_hash']:raise RuntimeError('Committed configuration changed: manual review')
            self.service.start();self.service.ready(current);self.finish(tx,'ACTIVATED');return
        if tx['phase']!='prepared' or sha(current) not in (tx['old_hash'],tx['new_hash']):raise RuntimeError('Unexpected configuration revision: manual review')
        self.service.stop()
        if sha(private(self.ini)) not in (tx['old_hash'],tx['new_hash']):raise RuntimeError('Configuration changed during shutdown: manual review')
        atomic(self.ini,old);self.service.start();self.service.ready(old);self.finish(tx,'ROLLED BACK')
    @transaction_guard
    def activate(self):
        if os.path.lexists(self.journal):raise RuntimeError('Pending recovery')
        # Only a readable, root-private, unchanged request can be rejected and
        # cleared. No configuration or service changes occur during preflight.
        q=private(self.queue,65536)
        oldport=None
        try:
            old=private(self.ini);oldport=portof(old);draft=private(self.draft,65536)
            new,oldport,newport=render(old,draft)
            if json.loads(q)!={'revision':sha(old),'draft_revision':sha(draft)}:raise RuntimeError('Stale activation request')
            self.service.preflight(old,new)
        except Exception:
            if os.path.lexists(self.journal) or private(self.queue,65536)!=q:
                raise RuntimeError('Activation state changed; manual review required')
            # A failed preflight used to leave the request queued indefinitely,
            # blocking every administrative mutation. Retain the draft, record
            # a non-sensitive terminal result, and release the unchanged queue.
            st=self.queue.stat()
            rid='rejected-'+sha(q+f':{st.st_ino}:{st.st_mtime_ns}'.encode())[:32]
            self.finish({'id':rid,'old_port':oldport,'new_port':oldport,'draft_hash':'','queue_hash':sha(q)},'REJECTED')
            return
        bid=str(time.time_ns());atomic(self.backups/(bid+'.ini'),old)
        tx={'id':bid,'old_hash':sha(old),'new_hash':sha(new),'draft_hash':sha(draft),'queue_hash':sha(q),'old_port':oldport,'new_port':newport,'phase':'prepared'}
        # Persist intent BEFORE stopping; recovery can safely start the old service.
        dump(self.journal,tx)
        try:
            self.service.stop()
            if private(self.ini)!=old or private(self.draft,65536)!=draft or private(self.queue,65536)!=q:raise RuntimeError('Concurrent configuration change')
            atomic(self.ini,new);self.service.start();self.service.ready(new)
            if private(self.ini)!=new:raise RuntimeError('Configuration changed during activation')
            tx['phase']='committed';dump(self.journal,tx)
        except Exception:
            self.recover();return
        self.finish(tx,'ACTIVATED')

# Match the reflector's built-in protocol table, including SVX aliases.
PROTOCOL_NAMES = {'MMDVMClient': 'mmdvmclient', 'SvxReflector': 'svxreflector', 'SVX': 'svx', 'SVXServer': 'svx', 'DCSClient': 'dcsclient', 'DExtraClient': 'dextraclient', 'DPlusClient': 'dplusclient', 'YSFClient': 'ysfclient', 'DExtra': 'dextra', 'DPlus': 'dplus', 'DCS': 'dcs', 'DMRPlus': 'dmrplus', 'MMDVM': 'dmrmmdvm', 'YSF': 'ysf', 'M17': 'm17', 'NXDN': 'nxdn', 'P25': 'p25', 'USRP': 'usrp', 'URF': 'urf', 'XLXPeer': 'xlxpeer', 'G3': 'g3', 'OpenBridge': 'openbridge'}
def expected_modules(raw):
    v=values(raw); membership=v.get(('Modules','Modules'),[])
    if len(membership)!=1 or not re.fullmatch('[A-Z]{1,26}',membership[0]) or len(set(membership[0]))!=len(membership[0]):raise RuntimeError('Invalid membership baseline')
    result={}
    for letter in membership[0]:
        p=v.get(('Modules','Protocols'+letter),[])
        if not p:result[letter]=set(PROTOCOL_NAMES);continue
        if len(p)!=1:raise RuntimeError('Duplicate module protocol setting')
        wanted=set(re.split(r'[, \t]+',p[0].strip()))-{''}
        if not wanted<=set(PROTOCOL_NAMES):raise RuntimeError('Unverified protocol name')
        kinds={PROTOCOL_NAMES[n] for n in wanted}
        result[letter]={n for n,k in PROTOCOL_NAMES.items() if k in kinds}
    return result

def modules_match(raw,running):
    expected=expected_modules(raw)
    return isinstance(running,dict) and set(running)==set(expected) and all(isinstance(running[k],list) and set(running[k])==expected[k] for k in expected)

class ProductionService:
    """Staged adapter, intentionally has no executable entry point for activation."""
    def __init__(self,policy):
        self.policy=policy
    def preflight(self,old,new):
        if not health(old,self.policy):raise RuntimeError('Production baseline unhealthy')
        expected_modules(old);expected_modules(new)
        endpoints(new)
        # Reject occupied target port before stopping, including unrelated processes.
        port=portof(new)
        if port!=portof(old) and any(re.search(r':'+str(port)+r'\s',l) for l in out('ss','-H','-lun').splitlines()):raise RuntimeError('Target UDP port already occupied')
        with tempfile.TemporaryDirectory(dir=STATE) as d:
            preview=Path(d)/'candidate.ini';atomic(preview,new)
            sp.run(['/usr/local/bin/urfd-inicheck','-q',str(preview)],check=True,stdout=sp.DEVNULL,stderr=sp.DEVNULL,timeout=45)
    def stop(self):
        sp.run(['systemctl','stop','urfd-ng.service'],check=True,timeout=110)
        if pid()!=0:raise RuntimeError('Reflector did not stop')
    def start(self):sp.run(['systemctl','start','urfd-ng.service'],check=True,timeout=110)
    def ready(self,b):
        wait(lambda:health(b,self.policy),120);time.sleep(3)
        if not health(b,self.policy):raise RuntimeError('Health not sustained')

def tests(root):
    # Use injected in-memory service operations, never systemctl stop/start.
    class Fake:
        def __init__(self):self.running=True;self.fail=False;self.crash=False
        def preflight(self,old,new):pass
        def stop(self):self.running=False
        def start(self):
            if self.crash:self.crash=False;raise KeyboardInterrupt()
            self.running=True
        def ready(self,b):
            if self.fail:self.fail=False;raise RuntimeError('Injected health failure')
            assert self.running
    d=root/'transaction-tests';d.mkdir(mode=0o700);ini=d/'urfd.ini';old=b'[M17]\nPort = 17000\n';atomic(ini,old);svc=Fake();e=Engine(ini,d,svc)
    def stage(port):
        current=private(ini);candidate=re.sub(rb'Port = [0-9]+\n',b'Port = '+str(port).encode()+b'\n',current);payload={'revision':sha(current),'restart_required':True,'candidate_revision':sha(candidate),'changes':[{'section':'M17','key':'Port','value':str(port)}]};dump(e.draft,payload);dump(e.queue,{'revision':sha(current),'draft_revision':sha(private(e.draft))})
    def check(v,label):
        if not v:raise RuntimeError(label)
        print('[PASS]',label,flush=True)
    try:
        stage(17001);e.activate();check(portof(private(ini))==17001 and not e.draft.exists() and not e.journal.exists(),'Simulated successful activation')
        current=private(ini);stage(17002);payload=private(e.draft);svc.fail=True;e.activate();check(private(ini)==current and private(e.draft)==payload and svc.running,'Simulated health failure restores exact INI')
        stage(17002);svc.crash=True
        try:e.activate()
        except KeyboardInterrupt:pass
        else:raise RuntimeError('Crash injection failed')
        check(e.journal.exists() and portof(private(ini))==17002,'Durable journal survives simulated interruption')
        e.close();e=Engine(ini,d,svc);e.recover();check(private(ini)==current and e.draft.exists() and not e.journal.exists(),'Simulated supervisor recovery')
        stage(17002);e.activate();check(portof(private(ini))==17002 and not e.draft.exists(),'Simulated retry succeeds')
        stage(17003);dump(e.queue,{'revision':'invalid','draft_revision':'invalid'})
        e.activate();check(portof(private(ini))==17002 and not e.journal.exists() and not e.queue.exists() and e.draft.exists(),'Stale queue rejected before service changes')
        check(len({x['transaction'] for x in json.loads(private(e.history))})==5,'Unique transaction audit records')
    finally:e.close()

if __name__ == "__main__":
    sys.exit("Import this review module for tests; no standalone activation entry point.")
