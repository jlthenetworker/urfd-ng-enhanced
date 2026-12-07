import configparser, json, os, pathlib, subprocess, tempfile, unittest
ROOT=pathlib.Path(__file__).resolve().parents[1]

def load_wizard():
    from importlib import import_module
    import sys
    from unittest.mock import patch
    with patch.object(sys,'path',[str(ROOT/'installer'),*sys.path]):
        return import_module('wizard')

class WizardTests(unittest.TestCase):
    def invoke(self,out,answers,*opts):
        return subprocess.run(['sh',str(ROOT/'setup.sh'),'--output',str(out),*opts],input=answers,text=True,capture_output=True,timeout=15)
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
    def test_hotspot_wizard_flags(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out'
            r=self.invoke(p,'URF999\nBZ\nM17,MMDVM\nyes\n','--mmdvm-default-module','Z','--require-hotspot-passwords')
            self.assertEqual(r.returncode,0,r.stdout+r.stderr)
            c=configparser.ConfigParser();c.read(p/'urfd.ini')
            self.assertEqual(c['MMDVM']['AutoLinkModule'],'Z')
            self.assertTrue(c['MMDVM'].getboolean('RequireAuth'))
            self.assertIn('MMDVM startup module: Z',r.stdout)
    def test_hotspot_prompt_retries_within_selected_modules(self):
        from unittest.mock import patch
        from io import StringIO
        wizard=load_wizard()
        entered=StringIO('URF999\nBZ\nM17,MMDVM\nA\nz\n')
        entered.isatty=lambda: True
        with patch('sys.stdin',entered), patch('sys.stdout',new_callable=StringIO) as out:
            options=wizard.collect()
        self.assertEqual(options['mmdvm_default_module'],'Z')
        self.assertIn('Choose one of BZ or none',out.getvalue())
    def test_unattended_hotspot_uses_first_entered_module(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out'
            r=self.invoke(p,'URF999\nZA\nMMDVM\nyes\n')
            self.assertEqual(r.returncode,0,r.stderr)
            c=configparser.ConfigParser();c.read(p/'urfd.ini')
            self.assertEqual(c['MMDVM']['AutoLinkModule'],'Z')
    def test_certbot_setup_runs_only_after_confirming_an_https_install(self):
        from unittest.mock import patch
        wizard=load_wizard()
        https=('reflector.example.com','operator@example.com')
        for tls, confirmation, expected in ((https,'no',[]), (https,'INSTALL ON FRESH VM',['confirm','certbot','build']),
                                            (None,'INSTALL ON FRESH VM',['confirm','build'])):
            with self.subTest(https=bool(tls),confirmation=confirmation):
                steps=[]
                def confirm(_):
                    if confirmation=='INSTALL ON FRESH VM': steps.append('confirm')
                    return confirmation
                def stop_before_build(*args, **kwargs):
                    steps.append('build')
                    raise RuntimeError('build intentionally stopped')
                with patch('builtins.input', side_effect=confirm), patch.object(wizard,'assert_fresh'), \
                        patch.object(wizard.tls,'preflight'), patch.object(wizard,'generate',return_value={}), \
                        patch.object(wizard.tls,'ensure_certbot',side_effect=lambda run: steps.append('certbot')), \
                        patch.object(wizard.tempfile,'TemporaryDirectory',side_effect=stop_before_build):
                    if confirmation=='no': wizard.install({'protocols':()},tls)
                    else:
                        with self.assertRaisesRegex(RuntimeError,'build intentionally stopped'):
                            wizard.install({'protocols':()},tls)
                self.assertEqual(steps,expected)
    def test_interactive_install_menu_dispatch(self):
        from unittest.mock import patch
        from io import StringIO
        wizard=load_wizard()
        for choice, https, public in [('1',False,False),('2',True,False),('3',False,True),('4',True,True)]:
            with self.subTest(choice=choice):
                answers='bad\n'+choice+'\nURF999\nA\nM17\n'
                if https: answers+='reflector.example.com\nadmin@example.com\n'
                if public: answers+='8.8.4.4\n'
                stream=StringIO(answers); stream.isatty=lambda: True
                with patch('sys.stdin',stream),patch('sys.stdout',new_callable=StringIO) as output, \
                        patch.object(wizard.os,'geteuid',return_value=0),patch.object(wizard,'assert_fresh'), \
                        patch.object(wizard,'install') as install:
                    wizard.main([])
                install.assert_called_once()
                options, tls=install.call_args.args
                self.assertEqual(bool(tls),https)
                self.assertEqual(options.get('bind')=='0.0.0.0',public)
                self.assertIn('Choose',output.getvalue())
                self.assertEqual('HTTPS dependency: certbot' in output.getvalue(),https)
    def test_menu_elevates_only_after_install_selection(self):
        from unittest.mock import patch
        from io import StringIO
        wizard=load_wizard()
        for answers, expected_flags in [('0\n',None),('5\nURF999\nA\nM17\nno\n',None),('4\n',['--install','--https','--public-radio'])]:
            with self.subTest(answers=answers):
                stream=StringIO(answers); stream.isatty=lambda: True
                with patch('sys.stdin',stream), patch('sys.stdout',new_callable=StringIO), \
                        patch.object(wizard.os,'geteuid',return_value=1000), \
                        patch.object(wizard.os,'execv') as escalate, patch.object(wizard,'assert_fresh') as preflight, \
                        patch.object(wizard,'install') as install, patch.object(wizard,'preview') as preview:
                    wizard.main([])
                preflight.assert_not_called(); install.assert_not_called(); preview.assert_not_called()
                if expected_flags:
                    escalate.assert_called_once()
                    command, args = escalate.call_args.args
                    self.assertEqual(command,'/usr/bin/sudo')
                    self.assertEqual(args[:3],['/usr/bin/sudo','--','/usr/bin/python3'])
                    self.assertEqual(args[4:],expected_flags)
                else:
                    escalate.assert_not_called()
if __name__=='__main__': unittest.main(verbosity=2)
