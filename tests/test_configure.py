import configparser, importlib.util, json, pathlib, subprocess, sys, tempfile, unittest
ROOT=pathlib.Path(__file__).resolve().parents[1]
def load(name,path):
    s=importlib.util.spec_from_file_location(name,path); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); return m
cfg=load('configure',ROOT/'installer/configure.py'); engine=load('activation_engine',ROOT/'supervisor/activation-engine.py')
def parse(s):
    c=configparser.ConfigParser(interpolation=None); c.optionxform=str; c.read_string(s); return c
class ConfigTests(unittest.TestCase):
    def gen(self,**kw): return cfg.generate('URF999','https://reflector.example.com',**kw)
    def test_default(self):
        f=self.gen(); c=parse(f['urfd.ini']); self.assertEqual(c['Modules']['Modules'],'A'); self.assertEqual(c['Modules']['ProtocolsA'],'M17'); self.assertEqual(c['Transcoder']['Port'],'0'); self.assertNotIn('tcd.ini',f)
        self.assertEqual(c['MMDVMClient']['Enable'],'false'); self.assertEqual(c['CallingHome']['Enable'],'false'); self.assertEqual(c['DHT']['Enable'],'false'); self.assertEqual(c['Admin']['BindingAddress'],'127.0.0.1'); self.assertEqual(c['WebSocket']['BindingAddress'],'127.0.0.1')
        self.assertEqual(engine.endpoints(f['urfd.ini'].encode())[0],{('tcp','127.0.0.1:10101'),('tcp','127.0.0.1:10102'),('udp','127.0.0.1:17000')}); self.assertEqual(engine.required_tc_sessions(f['urfd.ini'].encode(),json.loads(f['health-policy.json'])),0)
    def test_unique(self): self.assertNotEqual(parse(self.gen()['urfd.ini'])['Admin']['Password'],parse(self.gen()['urfd.ini'])['Admin']['Password'])
    def test_dmr_protocols_enable_directory_and_keep_local_data(self):
        for protocol in ('MMDVM', 'DMRPlus'):
            with self.subTest(protocol=protocol):
                files = self.gen(protocols=('M17', protocol), data_dir='/custom/urf')
                self.assertEqual(dict(parse(files['urfd.ini'])['DMR ID DB']), {
                    'Mode': 'both', 'URL': 'https://radioid.net/static/user.csv',
                    'RefreshMin': '1440', 'FilePath': '/custom/urf/dmrid.dat',
                })
                self.assertEqual(files['dmrid.dat'], '')

    def test_nxdn_protocol_enables_directory_and_keeps_local_data(self):
        # Issue #51: an empty file-only NXDN database drops every NXDN voice stream.
        files = self.gen(protocols=('M17', 'NXDN'), nxdn_id=123, data_dir='/custom/urf')
        config = parse(files['urfd.ini'])
        self.assertEqual(dict(config['NXDN ID DB']), {
            'Mode': 'both', 'URL': 'https://radioid.net/static/nxdn.csv',
            'RefreshMin': '1440', 'FilePath': '/custom/urf/nxdn.dat',
        })
        self.assertEqual(files['nxdn.dat'], '')
        self.assertEqual(dict(config['DMR ID DB']), {'Mode': 'file', 'FilePath': '/custom/urf/dmrid.dat'})

    def test_other_lookup_defaults_remain_file_only(self):
        for protocols in (('M17',), ('MMDVM',)):
            with self.subTest(protocols=protocols):
                files = self.gen(protocols=protocols)
                config = parse(files['urfd.ini'])
                lookups = [('NXDN ID DB', 'nxdn.dat'), ('YSF TX/RX DB', 'ysfnode.dat')]
                if 'MMDVM' not in protocols:
                    lookups.append(('DMR ID DB', 'dmrid.dat'))
                for section, name in lookups:
                    self.assertEqual(dict(config[section]), {
                        'Mode': 'file', 'FilePath': '/usr/local/etc/urfd-ng/' + name,
                    })
                    self.assertEqual(files[name], '')
    def test_all_modules(self):
        c=parse(self.gen(modules='ABCDEFGHIJKLMNOPQRSTUVWXYZ')['urfd.ini']); self.assertEqual(len(c['Modules']['Modules']),26); self.assertTrue(all(c['Modules']['Protocols'+m]=='M17' for m in c['Modules']['Modules']))
    def test_tc(self):
        f=self.gen(modules='ABC',tc_modules='BC',sessions=2); c=parse(f['urfd.ini']); t=parse('[TCD]\n'+f['tcd.ini']); self.assertEqual(c['Transcoder']['Password'],t['TCD']['Password']); self.assertNotEqual(c['Admin']['Password'],t['TCD']['Password']); self.assertEqual(engine.required_tc_sessions(f['urfd.ini'].encode(),json.loads(f['health-policy.json'])),2)
    def test_multimode(self):
        f=self.gen(protocols=('M17','P25','NXDN','YSF','MMDVM'),p25_id=123,nxdn_id=123); c=parse(f['urfd.ini']); self.assertEqual(c['MMDVM']['RequireAuth'],'false'); self.assertEqual(len(engine.endpoints(f['urfd.ini'].encode())[0]),7)
        self.assertEqual(c['MMDVM']['AutoLinkModule'],'A')
    def test_listener_defaults_use_d_without_enabling_protocols(self):
        listeners = ('YSF', 'P25', 'NXDN', 'MMDVM')
        for protocols in (('M17',), listeners):
            with self.subTest(protocols=protocols):
                c = parse(self.gen(modules='AD', protocols=protocols, p25_id=123, nxdn_id=456)['urfd.ini'])
                for name in listeners:
                    self.assertEqual(c[name].get('AutoLinkModule'), 'D', name)
                    self.assertEqual(c[name].getboolean('Enable'), name in protocols)

    def test_listener_defaults_do_not_reference_missing_d(self):
        c = parse(self.gen(modules='BZ', protocols=('YSF', 'P25', 'NXDN', 'MMDVM'), p25_id=123, nxdn_id=456)['urfd.ini'])
        for name in ('YSF', 'P25', 'NXDN'):
            self.assertNotIn('AutoLinkModule', c[name])
        self.assertEqual(c['MMDVM']['AutoLinkModule'], 'B')

    def test_d_does_not_override_explicit_hotspot_choice(self):
        for explicit in ('A', 'none'):
            c = parse(self.gen(modules='AD', protocols=('MMDVM',), mmdvm_default_module=explicit)['urfd.ini'])
            self.assertEqual(c['MMDVM'].get('AutoLinkModule'), None if explicit == 'none' else explicit)

    def test_hotspot_module_choice_and_password_opt_in(self):
        c=parse(self.gen(modules='BZ',protocols=('M17','MMDVM'),mmdvm_default_module='Z',mmdvm_require_auth=True)['urfd.ini'])
        self.assertEqual(c['MMDVM']['AutoLinkModule'],'Z')
        self.assertTrue(c['MMDVM'].getboolean('RequireAuth'))
        self.assertTrue(c['Admin'].getboolean('Enable'))
        self.assertEqual(c['Admin']['BindingAddress'],'127.0.0.1')
    def test_hotspot_can_start_unlinked(self):
        c=parse(self.gen(protocols=('MMDVM',),mmdvm_default_module='none')['urfd.ini'])
        self.assertNotIn('AutoLinkModule',c['MMDVM'])
    def test_hotspot_defaults_to_first_entered_module(self):
        c=parse(self.gen(modules='ZA',protocols=('MMDVM',))['urfd.ini'])
        self.assertEqual(c['Modules']['Modules'],'AZ')
        self.assertEqual(c['MMDVM']['AutoLinkModule'],'Z')
    def test_invalid_hotspot_module(self):
        for module in ('Z','AB','A\nZ',''):
            with self.subTest(module=module),self.assertRaisesRegex(ValueError,'default module'):
                self.gen(modules='AB',protocols=('MMDVM',),mmdvm_default_module=module)
        with self.assertRaisesRegex(ValueError,'requires MMDVM'):
            self.gen(mmdvm_default_module='A')
    def test_invalid(self):
        for kw in ({'modules':'AA'},{'modules':''},{'modules':'A\nB'},{'protocols':('bad',)},{'protocols':('P25',)},{'bind':'0.0.0.0'},{'tc_modules':'Z','sessions':1},{'sessions':1},{'tc_modules':'A','sessions':0},{'data_dir':'/tmp/../etc'}):
            with self.subTest(kw=kw),self.assertRaises(ValueError): self.gen(**kw)
    def test_private_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=pathlib.Path(tmp)/'out'; cmd=[sys.executable,str(ROOT/'installer/configure.py'),str(target),'--callsign','URF999','--url','https://reflector.example.com']; subprocess.run(cmd,check=True,capture_output=True); old=(target/'urfd.ini').read_bytes(); self.assertEqual(target.stat().st_mode&0o777,0o700); self.assertTrue(all(p.stat().st_mode&0o777==0o600 for p in target.iterdir())); self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0); self.assertEqual((target/'urfd.ini').read_bytes(),old)
if __name__=='__main__': unittest.main(verbosity=2)
