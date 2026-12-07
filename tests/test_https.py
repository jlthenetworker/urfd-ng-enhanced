import pathlib,sys,tempfile,subprocess,unittest,configparser
from unittest.mock import Mock, call, patch
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
import https_setup as tls
import wizard as w
class HttpsTests(unittest.TestCase):
    def test_validation(self):
        tls.validate('reflector.example.com','operator@example.com')
        for host in ('localhost','127.0.0.1','bad;name.example.com','*.example.com','a..example.com','-a.example.com'):
            with self.assertRaises(ValueError):tls.validate(host,'operator@example.com')
        with self.assertRaises(ValueError):tls.validate('reflector.example.com','--bad')
    def test_installs_missing_certbot_using_apt(self):
        run=Mock()
        with patch('shutil.which',side_effect=[None,None,'/usr/bin/certbot']), patch('os.path.lexists',return_value=False), \
                patch('os.path.islink',return_value=False):
            tls.ensure_certbot(run)
        self.assertEqual(run.call_args_list,[call('/usr/bin/apt-get','update',timeout=300,umask=0o022),
                                            call('/usr/bin/apt-get','install','-y','certbot',timeout=600,umask=0o022)])
    def test_existing_certbot_skips_apt(self):
        run=Mock()
        with patch('shutil.which',return_value='/usr/bin/certbot'), patch('os.path.islink',return_value=False):
            tls.ensure_certbot(run)
        run.assert_not_called()
    def test_existing_snap_certbot_outside_path_does_not_install_another_copy(self):
        run=Mock()
        with patch('shutil.which',return_value=None), \
                patch('os.path.lexists',side_effect=lambda p: str(p)=='/snap/bin/certbot'), \
                self.assertRaisesRegex(RuntimeError,'will not install a second copy'):
            tls.ensure_certbot(run)
        run.assert_not_called()
    def test_snap_symlink_at_apt_path_is_not_reused(self):
        run=Mock()
        with patch('shutil.which',return_value='/usr/bin/certbot'), patch('os.path.islink',return_value=True), \
                self.assertRaisesRegex(RuntimeError,'will not install a second copy'):
            tls.ensure_certbot(run)
        run.assert_not_called()
    def test_apt_success_without_executable_is_rejected(self):
        run=Mock()
        with patch('shutil.which',return_value=None), patch('os.path.lexists',return_value=False), \
                self.assertRaisesRegex(RuntimeError,'APT completed, but /usr/bin/certbot is unavailable'):
            tls.ensure_certbot(run)
        self.assertEqual(run.call_count,2)
    def test_failed_apt_stops_certificate_setup(self):
        run=Mock(side_effect=subprocess.CalledProcessError(100,['apt-get','update']))
        with patch('shutil.which',return_value=None), patch('os.path.lexists',return_value=False), \
                self.assertRaisesRegex(RuntimeError,'Could not install certbot'):
            tls.ensure_certbot(run)
        run.assert_called_once_with('/usr/bin/apt-get','update',timeout=300,umask=0o022)
    def test_https_preflight_can_check_inputs_before_certbot_is_installed(self):
        with patch('shutil.which',return_value=None), patch('socket.getaddrinfo',return_value=[object()]), \
                patch('socket.socket'), patch('os.path.lexists',return_value=False):
            tls.preflight('reflector.example.com','operator@example.com')
    def test_bootstrap(self):
        s=tls.nginx_config(w.NGINX,'reflector.example.com')
        self.assertIn('listen 80;',s);self.assertIn('return 404;',s);self.assertNotIn('listen 443',s)
        self.assertEqual(s.count('proxy_pass'),1);self.assertIn('listen 127.0.0.1:8080;',s)
    def test_final(self):
        s=tls.nginx_config(w.NGINX,'reflector.example.com',True)
        self.assertIn('listen 443 ssl;',s);self.assertIn('return 301 https://reflector.example.com$request_uri;',s)
        self.assertIn('/etc/letsencrypt/live/reflector.example.com/fullchain.pem',s)
        self.assertEqual(s.count('proxy_pass http://127.0.0.1:10102;'),2)
        self.assertEqual(s.count('{'),s.count('}'))
    def test_issuance(self):
        r=Mock();tls.issue('reflector.example.com','operator@example.com',r)
        self.assertEqual(r.call_args.args[0],'/usr/bin/certbot')
        self.assertIn('--webroot',r.call_args.args);self.assertNotIn('--standalone',r.call_args.args)
        self.assertEqual(r.call_args.args[-1],'reflector.example.com')
    def test_hook(self):
        s=tls.hook('reflector.example.com');self.assertIn('RENEWED_LINEAGE',s);self.assertIn('systemctl reload urf-review-web',s)
        subprocess.run(['sh','-n'],input=s,text=True,check=True)
        subprocess.run(['sh','-c',s],env={'RENEWED_LINEAGE':'/unrelated'},check=True)
    def test_preview(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'preview';r=subprocess.run(['sh',str(ROOT/'setup.sh'),'--https','--output',str(p)],input='URF999\nABC\nM17\nreflector.example.com\noperator@example.com\nyes\n',text=True,capture_output=True,timeout=15)
            self.assertEqual(r.returncode,0,r.stderr)
            c=configparser.ConfigParser();c.read(p/'urfd.ini');self.assertEqual(c['Names']['DashboardUrl'],'https://reflector.example.com/')
            self.assertEqual(c['IP Addresses']['IPv4Binding'],'127.0.0.1');self.assertEqual(c['Admin']['BindingAddress'],'127.0.0.1')
            self.assertNotIn(c['Admin']['Password'],r.stdout+r.stderr)
            self.assertTrue((p/'nginx-https.conf.example').exists());self.assertTrue(all(f.stat().st_mode&0o777==0o600 for f in p.iterdir()))
if __name__=='__main__':unittest.main()
