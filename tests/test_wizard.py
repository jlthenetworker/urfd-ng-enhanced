import configparser, json, os, pathlib, subprocess, tempfile, unittest
ROOT=pathlib.Path(__file__).resolve().parents[1]
class WizardTests(unittest.TestCase):
    def invoke(self,out,answers):
        return subprocess.run(['sh',str(ROOT/'setup.sh'),'--output',str(out)],input=answers,text=True,capture_output=True,timeout=15)
    def test_preview_private(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out'; r=self.invoke(p,'URF999\nABC\nM17\nyes\n'); self.assertEqual(r.returncode,0,r.stderr)
            c=configparser.ConfigParser(interpolation=None);c.read(p/'urfd.ini')
            self.assertEqual(c['Modules']['Modules'],'ABC'); self.assertNotIn(c['Admin']['Password'],r.stdout+r.stderr)
            self.assertEqual(p.stat().st_mode&0o777,0o700);self.assertTrue(all(f.stat().st_mode&0o777==0o600 for f in p.iterdir()))
            self.assertEqual(json.loads((p/'health-policy.json').read_text()),{'required_transcoder_sessions':0,'required_bridge_names':[],'activation_allowed':False})
            self.assertIn('listen 127.0.0.1:8080;', (p/'nginx.conf.example').read_text());self.assertIn('proxy_pass http://127.0.0.1:10102;', (p/'nginx.conf.example').read_text())
    def test_cancel(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out';r=self.invoke(p,'URF999\nA\nM17\nno\n');self.assertEqual(r.returncode,0);self.assertFalse(p.exists())
    def test_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out';p.mkdir();(p/'urfd.ini').write_text('preserve');r=self.invoke(p,'URF999\nA\nM17\nyes\n');self.assertNotEqual(r.returncode,0);self.assertEqual((p/'urfd.ini').read_text(),'preserve')
    def test_reprompt(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out';r=self.invoke(p,'BAD\nA\nM17\nURF999\nABCDEFGHIJKLMNOPQRSTUVWXYZ\nM17\nyes\n');self.assertEqual(r.returncode,0,r.stderr);self.assertIn('Invalid selection',r.stdout);self.assertIn('Modules = ABCDEFGHIJKLMNOPQRSTUVWXYZ',(p/'urfd.ini').read_text())
    def test_ids(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out';r=self.invoke(p,'URF999\nA\nP25,NXDN\n123\n456\nyes\n');self.assertEqual(r.returncode,0,r.stderr);c=configparser.ConfigParser();c.read(p/'urfd.ini');self.assertEqual(c['P25']['ReflectorID'],'123');self.assertEqual(c['NXDN']['ReflectorID'],'456')
if __name__=='__main__': unittest.main(verbosity=2)
