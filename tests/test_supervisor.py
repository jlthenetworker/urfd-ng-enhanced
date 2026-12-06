import importlib.util, json, pathlib, tempfile, unittest, os, sys
from unittest.mock import patch
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
from configure import generate

def load(name,file):
    spec=importlib.util.spec_from_file_location(name,ROOT/'supervisor'/file)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
m=load('engine','activation-engine.py'); runner=load('runner','urf-config-supervisor.py')

@unittest.skipUnless(os.geteuid()==0,'private ownership checks require root')
class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.state=pathlib.Path(self.tmp.name);self.ini=self.state/'urfd.ini'
        self.old=generate('URF999','http://127.0.0.1:8080/',modules='AB')['urfd.ini'].encode()
        m.atomic(self.ini,self.old);self.policy={'required_transcoder_sessions':0,'required_bridge_names':[]}
        m.dump(self.state/'health-policy.json',self.policy)
        self.calls=[];self.fail=False;self.crash=False
        self.mock1=patch.object(m,'health',return_value=True);self.mock1.start();self.addCleanup(self.mock1.stop)
        self.mock2=patch.object(m,'pid',return_value=123);self.mock2.start();self.addCleanup(self.mock2.stop)
        self.mock3=patch.object(runner,'verify_admin',return_value=True);self.mock3.start();self.addCleanup(self.mock3.stop)
    def path(self,s):return pathlib.Path(str(self.ini)+s)
    def arm(self):
        self.policy['activation_allowed']=True;m.dump(self.state/'health-policy.json',self.policy);m.atomic(self.path('.activation-enabled'),b'production-v1\n')
    def stage(self,port='17001'):
        old=m.private(self.ini);new=old.replace(b'Port = 17000\n',b'Port = '+port.encode()+b'\n');self.assertNotEqual(old,new)
        d={'revision':m.sha(old),'restart_required':True,'candidate_revision':m.sha(new),'changes':[{'section':'M17','key':'Port','value':port}]}
        m.dump(self.path('.general-draft.json'),d);m.dump(self.path('.activation-request.json'),{'revision':m.sha(old),'draft_revision':m.sha(m.private(self.path('.general-draft.json')))})
    def factory(self,mod,policy):
        owner=self
        class Service:
            def preflight(self,old,new):owner.calls.append('preflight')
            def stop(self):owner.calls.append('stop')
            def start(self):
                owner.calls.append('start')
                if owner.crash:owner.crash=False;raise KeyboardInterrupt()
            def ready(self,b):
                owner.calls.append('ready')
                if owner.fail:owner.fail=False;raise RuntimeError('injected')
        return Service()
    def cycle(self):return runner.cycle(m,self.ini,self.state,self.factory)
    def test_default_monitor(self):
        s=self.cycle();self.assertTrue(s['healthy']);self.assertFalse(s['activation_enabled']);self.assertEqual(self.calls,[])
    def test_unarmed_queue(self):
        self.stage();s=self.cycle();self.assertFalse(s['healthy']);self.assertEqual(self.calls,[]);self.assertEqual(m.private(self.ini),self.old)
    def test_marker_without_policy(self):
        m.atomic(self.path('.activation-enabled'),b'production-v1\n');self.stage();s=self.cycle();self.assertFalse(s['activation_enabled']);self.assertEqual(self.calls,[])
    def test_activation(self):
        self.arm();self.stage();s=self.cycle();self.assertTrue(s['healthy']);self.assertTrue(s['activation_enabled']);self.assertEqual(m.portof(m.private(self.ini)),17001);self.assertFalse(self.path('.general-draft.json').exists());self.assertEqual(self.calls,['preflight','stop','start','ready'])
    def test_rollback(self):
        self.arm();self.stage();self.fail=True;self.cycle();self.assertEqual(m.private(self.ini),self.old);self.assertTrue(self.path('.general-draft.json').exists());self.assertEqual(json.loads(m.private(self.path('.activation-history.json')))[-1]['result'],'ROLLED BACK')
    def test_recover(self):
        self.arm();self.stage();self.crash=True
        with self.assertRaises(KeyboardInterrupt):self.cycle()
        self.assertTrue(self.path('.activation-transaction.json').exists());self.cycle();self.assertEqual(m.private(self.ini),self.old);self.assertFalse(self.path('.activation-transaction.json').exists())
    def test_membership_hash(self):
        self.arm();old=m.private(self.ini);new=old.replace(b'[Modules]\n',b'[Modules]\nDescriptionZ = Module Z\nProtocolsZ = M17\n').replace(b'Modules = AB\n',b'Modules = ABZ\n');d={'revision':m.sha(old),'restart_required':True,'candidate_revision':m.sha(new),'changes':[{'section':'Modules','key':'Modules','value':'ABZ'}]};m.dump(self.path('.general-draft.json'),d);m.dump(self.path('.activation-request.json'),{'revision':m.sha(old),'draft_revision':m.sha(m.private(self.path('.general-draft.json')))})
        self.cycle();self.assertEqual(m.private(self.ini),new);self.assertEqual(m.expected_modules(new)['Z'],{'M17'})
    def test_candidate_mismatch_rejected(self):
        self.arm();self.stage();p=self.path('.general-draft.json');d=json.loads(m.private(p));d['candidate_revision']='0'*64;m.dump(p,d)
        m.dump(self.path('.activation-request.json'),{'revision':m.sha(self.old),'draft_revision':m.sha(m.private(p))})
        self.cycle();self.assertEqual(m.private(self.ini),self.old);self.assertNotIn('stop',self.calls)
        self.assertEqual(json.loads(m.private(self.path('.activation-history.json')))[-1]['result'],'REJECTED')
    def cli(self,action,answer=runner.CONFIRM,healthy=True):
        out=[]
        def fake_await(state,enabled,timeout=60):return healthy
        with patch.object(runner,'_await',fake_await),patch.object(runner,'_health',return_value={'healthy':True}),\
             patch.object(runner.subprocess,'run',return_value=type('R',(),{'returncode':0})()):
            rc=runner.activation(m,action,self.ini,self.state,confirm=lambda _:answer,out=lambda *a:out.append(' '.join(map(str,a))))
        return rc,out
    def armed(self):
        return self.path('.activation-enabled').exists() and json.loads(m.private(self.state/'health-policy.json'))['activation_allowed'] is True
    def test_cli_enable_disable(self):
        self.assertEqual(self.cli('enable')[0],0);self.assertTrue(self.armed())
        self.assertEqual(m.private(self.path('.activation-enabled')),b'production-v1\n')
        self.assertEqual(self.cli('status')[0],0)
        self.assertEqual(self.cli('disable')[0],0);self.assertFalse(self.path('.activation-enabled').exists())
        self.assertIs(json.loads(m.private(self.state/'health-policy.json'))['activation_allowed'],False)
    def test_cli_requires_exact_confirmation(self):
        self.assertEqual(self.cli('enable',answer='yes')[0],1);self.assertFalse(self.path('.activation-enabled').exists())
    def test_cli_refuses_with_pending_request(self):
        self.stage()
        with self.assertRaises(RuntimeError):self.cli('enable')
        self.assertFalse(self.path('.activation-enabled').exists())
    def test_cli_refuses_when_lock_held(self):
        import fcntl
        fd=os.open(str(self.ini)+'.transaction.lock',os.O_RDWR|os.O_CREAT,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            with self.assertRaises(RuntimeError):self.cli('enable')
        finally:os.close(fd)
        self.assertFalse(self.path('.activation-enabled').exists())
    def test_cli_unconfirmed_enable_reverts(self):
        with self.assertRaises(RuntimeError):self.cli('enable',healthy=False)
        self.assertFalse(self.armed());self.assertFalse(self.path('.activation-enabled').exists())
    def test_invalid_marker(self):
        self.arm();m.atomic(self.path('.activation-enabled'),b'bad\n');self.stage();self.assertFalse(self.cycle()['healthy']);self.assertEqual(self.calls,[])

    def test_preflight_rejection_releases_queue(self):
        self.arm();self.stage()
        owner=self
        class Rejected:
            def preflight(self,old,new):raise RuntimeError('simulated occupied port')
            def stop(self):owner.fail('must not stop')
        s=runner.cycle(m,self.ini,self.state,lambda *_:Rejected())
        self.assertTrue(s['healthy']);self.assertEqual(m.private(self.ini),self.old)
        self.assertTrue(self.path('.general-draft.json').exists());self.assertFalse(self.path('.activation-request.json').exists())
        self.assertFalse(self.path('.activation-transaction.json').exists())
        self.assertEqual(json.loads(m.private(self.path('.activation-history.json')))[-1]['result'],'REJECTED')
        self.cycle();self.assertEqual(m.private(self.ini),self.old)
    def test_unsafe_queue_retained(self):
        self.arm();self.stage();self.path('.activation-request.json').chmod(0o644)
        self.assertFalse(self.cycle()['healthy']);self.assertEqual(self.calls,[])
        self.assertTrue(self.path('.activation-request.json').exists())
    def test_supervisor_lock_symlink(self):
        (self.state/'transaction.lock').symlink_to(self.ini)
        self.arm();self.stage();self.assertFalse(self.cycle()['healthy']);self.assertEqual(self.calls,[])
    def test_hardlinked_private_file_rejected(self):
        os.link(self.ini,self.state/'alias')
        with self.assertRaises(RuntimeError):m.private(self.ini)
