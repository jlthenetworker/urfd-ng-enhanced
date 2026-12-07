import configparser, importlib.util, pathlib, subprocess, tempfile, unittest, sys
from unittest.mock import patch
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
from configure import generate
spec=importlib.util.spec_from_file_location('engine',ROOT/'supervisor/activation-engine.py'); engine=importlib.util.module_from_spec(spec);spec.loader.exec_module(engine)
class PublicRadioTests(unittest.TestCase):
    def preview(self,addr):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'preview'
            r=subprocess.run(['sh',str(ROOT/'setup.sh'),'--public-radio','--output',str(p)],input='URF999\nABC\nM17,YSF,MMDVM\n'+addr+'\nyes\n',text=True,capture_output=True,timeout=15)
            return r, (p/'urfd.ini').read_text() if p.exists() else ''
    def test_public_preview(self):
        r,s=self.preview('8.8.4.4');self.assertEqual(r.returncode,0,r.stderr)
        c=configparser.ConfigParser();c.read_string(s)
        self.assertEqual(c['IP Addresses']['IPv4Binding'],'0.0.0.0');self.assertEqual(c['IP Addresses']['IPv4External'],'8.8.4.4')
        self.assertEqual(c['Admin']['BindingAddress'],'127.0.0.1');self.assertEqual(c['WebSocket']['BindingAddress'],'127.0.0.1');self.assertEqual(c['MMDVM']['RequireAuth'],'false')
        self.assertEqual(c['MMDVM']['AutoLinkModule'],'A')
        self.assertEqual(c['CallingHome']['Enable'],'false');self.assertEqual(c['Transcoder']['Port'],'0');self.assertNotIn(c['Admin']['Password'],r.stdout+r.stderr)
    def test_invalid_external(self):
        for addr in ('127.0.0.1','10.0.0.1','224.0.0.1','0.0.0.0','not-an-ip'):
            r,s=self.preview(addr);self.assertNotEqual(r.returncode,0);self.assertEqual(s,'')
    def test_endpoint_policy(self):
        b=generate('URF999','http://127.0.0.1:8080/',protocols=('M17','YSF','MMDVM'),bind='0.0.0.0',external='8.8.4.4')['urfd.ini'].encode()
        expected,local=engine.endpoints(b)
        self.assertEqual(expected,{('tcp','127.0.0.1:10101'),('tcp','127.0.0.1:10102'),('udp','0.0.0.0:17000'),('udp','0.0.0.0:42000'),('udp','0.0.0.0:62030')});self.assertIsNone(local)
    def test_private_tcp_required(self):
        b=generate('URF999','http://127.0.0.1:8080/')['urfd.ini'].encode()
        with self.assertRaises(RuntimeError):engine.endpoints(b.replace(b'BindingAddress = 127.0.0.1',b'BindingAddress = 0.0.0.0'))
    def test_health_rejects_extra_tcp(self):
        b=generate('URF999','http://127.0.0.1:8080/')['urfd.ini'].encode();expected,_=engine.endpoints(b)
        listing='\n'.join(f'{proto} LISTEN 0 0 {addr} 0.0.0.0:* users:(("urfd-ng",pid=123,fd=9))' for proto,addr in expected)
        policy={'required_transcoder_sessions':0}
        def mockout(*args):
            if args[0]=='systemctl':return 'active'
            if '-lntup' in args:return listing
            return ''
        with patch.object(engine,'pid',return_value=123),patch.object(engine.os,'readlink',return_value='/usr/local/bin/urfd-ng'),patch.object(engine,'out',side_effect=mockout):
            self.assertTrue(engine.health(b,policy));listing+='\ntcp LISTEN 0 0 0.0.0.0:10101 0.0.0.0:* users:(("urfd-ng",pid=123,fd=10))';self.assertFalse(engine.health(b,policy))
if __name__=='__main__':unittest.main()
