import configparser, getpass, io, json, os, pathlib, runpy, secrets, signal, subprocess, tempfile, unittest, warnings
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import MagicMock, patch
ROOT=pathlib.Path(__file__).resolve().parents[1]

def load_wizard():
    from importlib import import_module
    import sys
    from unittest.mock import patch
    with patch.object(sys,'path',[str(ROOT/'installer'),*sys.path]):
        return import_module('wizard')

class WizardTests(unittest.TestCase):
    def test_updater_bootstrap_installs_only_missing_opt_in_packages(self):
        wizard = load_wizard()
        missing = ('bubblewrap', 'libseccomp2')

        def query(args, **kwargs):
            absent = args[-1] in missing
            return subprocess.CompletedProcess(args, int(absent), '' if absent else 'installed')

        with patch.object(wizard.subprocess, 'run', side_effect=query), \
                patch.object(wizard, 'run') as run, patch.object(wizard.shutil, 'which', return_value=True), \
                patch.object(wizard.Path, 'is_file', return_value=True):
            wizard.ensure_prerequisites()
            run.assert_not_called()
            wizard.ensure_prerequisites(approved_updates=True)
            self.assertEqual([call.args for call in run.call_args_list], [
                ('/usr/bin/apt-get', 'update'), ('/usr/bin/apt-get', 'install', '-y', *missing)])

    def test_package_bootstrap_only_installs_missing_and_blocks_stock_nginx(self):
        wizard = load_wizard()
        for missing, fail in (((), False), (('build-essential',), False),
                              (('build-essential', 'nginx'), False), (('nginx',), True)):
            with self.subTest(missing=missing, fail=fail), tempfile.TemporaryDirectory() as directory:
                policy = pathlib.Path(directory) / 'policy-rc.d'
                def query(args, **kwargs):
                    self.assertEqual(args[:3], ['/usr/bin/dpkg-query', '-W', '-f=${db:Status-Status}'])
                    return subprocess.CompletedProcess(args, int(args[3] in missing),
                                                       '' if args[3] in missing else 'installed')
                def command(*args, **kwargs):
                    if args[1] == 'install':
                        self.assertEqual(args[3:], missing)
                        self.assertEqual(kwargs['umask'], 0o022)
                        if 'nginx' in missing:
                            self.assertEqual(policy.read_text(), '#!/bin/sh\nexit 101\n')
                            self.assertEqual(policy.stat().st_mode & 0o777, 0o755)
                        if fail:
                            raise subprocess.CalledProcessError(100, args)
                    return subprocess.CompletedProcess(args, 0, 'loaded\n')
                with patch.object(wizard, 'SERVICE_POLICY', policy), patch.object(wizard.subprocess, 'run', side_effect=query), \
                        patch.object(wizard, 'run', side_effect=command) as run, \
                        patch.object(wizard.shutil, 'which', side_effect=lambda exe: exe), \
                        patch.object(wizard.Path, 'is_file', return_value=True):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, 'Could not prepare prerequisites'):
                            wizard.ensure_prerequisites()
                    else:
                        wizard.ensure_prerequisites()
                expected = ['update', 'install'] if missing else []
                if 'nginx' in missing:
                    expected += ['show', 'disable']
                self.assertEqual([call.args[1] for call in run.call_args_list], expected)
                self.assertFalse(policy.exists())

    def test_fresh_preflight_allows_missing_build_tools(self):
        wizard = load_wizard()
        with patch.object(wizard.os, 'geteuid', return_value=0), \
                patch.object(wizard.Path, 'read_text', return_value='ID=ubuntu\n'), \
                patch.object(wizard.Path, 'is_dir', return_value=True), \
                patch.object(wizard.os.path, 'lexists', return_value=False), \
                patch.object(wizard.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'not-found\n')), \
                patch.object(wizard.shutil, 'which', side_effect=lambda exe: exe if exe == 'systemctl' else None), \
                patch.object(wizard.socket, 'socket'):
            wizard.assert_fresh()

    def test_fresh_build_does_not_reuse_local_binaries_or_objects(self):
        wizard = load_wizard()
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source = root / 'source/reflector'
            source.mkdir(parents=True)
            config = root / 'source/config'
            config.mkdir()
            (config / 'urfd.mk').write_text('DHT = false\n')
            for name in ('AdminSocket.cpp', 'Makefile', 'urfd', 'inicheck', 'dbutil',
                         'AdminSocket.o', 'AdminSocket.d', 'urfd.mk'):
                (source / name).write_text(name)
            def inspect_staged_source(*args, **_):
                staged = pathlib.Path(args[args.index('-C') + 1])
                self.assertEqual({item.name for item in staged.iterdir()},
                                 {'AdminSocket.cpp', 'Makefile', 'urfd.mk'})
                self.assertEqual((staged / 'AdminSocket.cpp').read_text(), 'AdminSocket.cpp')
                self.assertEqual((staged / 'urfd.mk').read_text(), 'DHT = false\n')
                raise RuntimeError('stop at build boundary')

            with patch.object(wizard, 'ROOT', root), patch.object(wizard, 'assert_fresh'), \
                    patch.object(wizard, 'ensure_prerequisites'), \
                    patch.object(wizard, 'run', side_effect=inspect_staged_source), \
                    patch('sys.stdin', io.StringIO('INSTALL ON FRESH VM\n')), \
                    patch.object(wizard, 'generate', return_value={}):
                with self.assertRaisesRegex(RuntimeError, 'stop at build boundary'):
                    wizard.install({'protocols': ()})
            self.assertEqual((source / 'urfd').read_text(), 'urfd')

    def test_fresh_dashboard_check_rejects_stale_or_missing_served_scripts(self):
        wizard = load_wizard()

        class QuietHandler(SimpleHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for tree in ('installed', 'served'):
                path = root / tree
                (path / 'js').mkdir(parents=True)
                (path / 'index.html').write_text('<script src="js/dashboard.js"></script>'
                                                '<script src="js/admin.js"></script>')
                (path / 'js/admin.js').write_text('/* Admin */')
                (path / 'js/dashboard.js').write_text('/* Dashboard */')
            handler = partial(QuietHandler, directory=str(root / 'served'))
            with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
                serving = Thread(target=server.serve_forever, daemon=True)
                serving.start()
                try:
                    port = server.server_port
                    wizard.verify_dashboard(root / 'installed', port=port)
                    (root / 'served/js/admin.js').write_text('/* old Admin */')
                    with self.assertRaisesRegex(RuntimeError, 'js/admin.js'):
                        wizard.verify_dashboard(root / 'installed', port=port)
                    (root / 'served/js/admin.js').write_text('/* Admin */')
                    (root / 'served/js/dashboard.js').unlink()
                    with self.assertRaisesRegex(RuntimeError, 'js/dashboard.js'):
                        wizard.verify_dashboard(root / 'installed', port=port)
                finally:
                    server.shutdown()
                    serving.join()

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
            p=pathlib.Path(d)/'out';r=self.invoke(p,'BAD\nA\nM17\nURF999\nABCDEFGHIJKLMNOPQRSTUVWXYZ\nM17\nyes\n');self.assertEqual(r.returncode,0,r.stderr);self.assertIn('Invalid entry',r.stdout);self.assertIn('Modules = ABCDEFGHIJKLMNOPQRSTUVWXYZ',(p/'urfd.ini').read_text())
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
        self.assertIn('choose one of the enabled modules (BZ) or none',out.getvalue())
    def test_invalid_entries_reask_the_same_step(self):
        from io import StringIO
        wizard=load_wizard()
        entered=StringIO('BAD\nURF12\nurf123\nA1\nAA\nabc\nFOO\nM17,M17\nm17,p25,nxdn\nx\n0\n16777216\n42\n65536\n-3\n7\n')
        with patch('sys.stdin',entered), patch('sys.stdout',new_callable=StringIO) as out:
            options=wizard.collect()
        self.assertEqual((options['callsign'],options['modules'],options['protocols'],options['p25_id'],options['nxdn_id']),
                         ('URF123','ABC',('M17','P25','NXDN'),42,7))
        text=out.getvalue()
        for message in ('URF followed by exactly three','Each module letter may be entered only once','Enter one or more module letters',
                        'Unknown protocol FOO','Each protocol may be listed only once','P25 reflector ID must be a whole number from 1 to 16777215',
                        'NXDN reflector ID must be a whole number from 1 to 65535'):
            self.assertIn(message,text)
        self.assertNotIn('Invalid selection',text)
    def test_follow_up_prompts_reask_instead_of_stopping(self):
        from io import StringIO
        wizard=load_wizard()
        cases=((wizard.check_public_ipv4,'Public IPv4','999.1.1.1\n10.0.0.5\n203.0.113.9\n8.8.8.8\n','8.8.8.8',('four numbers','not a public')),
               (wizard.check_https_host,'Host','https://x.example.com/\nlocalhost\nReflector.Example.COM.\n','reflector.example.com',('public DNS hostname',)),
               (wizard.check_https_email,'Email','me\nme@example.com\n','me@example.com',('contact email address',)))
        for check,label,entered,expected,messages in cases:
            with self.subTest(label=label), patch('sys.stdin',StringIO(entered)), patch('sys.stdout',new_callable=StringIO) as out:
                self.assertEqual(wizard.ask_valid(label,check),expected)
                for message in messages: self.assertIn(message,out.getvalue())
        with patch('sys.stdin',StringIO('maybe\n\n')), patch('sys.stdout',new_callable=StringIO) as out:
            self.assertFalse(wizard.ask_yes_no('Preview?','no'))
        self.assertIn('Enter yes or no.',out.getvalue())
        with patch('sys.stdin',StringIO('install\ninstall on fresh vm\nINSTALL ON FRESH VM\n')), patch('sys.stdout',new_callable=StringIO) as out:
            self.assertTrue(wizard.confirm_install())
        self.assertEqual(out.getvalue().count('Invalid entry'),2)
        self.assertIn('exactly in capital letters',out.getvalue())
        with patch('sys.stdin',StringIO('yes please\nno\n')), patch('sys.stdout',new_callable=StringIO):
            self.assertFalse(wizard.confirm_install())
    def test_setup_script_reasks_preview_answer(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out';r=self.invoke(p,'URF999\nA\nM17\nsure\nyes\n')
            self.assertEqual(r.returncode,0,r.stderr);self.assertIn('Enter yes or no.',r.stdout);self.assertTrue((p/'urfd.ini').exists())
    def test_unattended_hotspot_uses_first_entered_module(self):
        with tempfile.TemporaryDirectory() as d:
            p=pathlib.Path(d)/'out'
            r=self.invoke(p,'URF999\nZA\nMMDVM\nyes\n')
            self.assertEqual(r.returncode,0,r.stderr)
            c=configparser.ConfigParser();c.read(p/'urfd.ini')
            self.assertEqual(c['MMDVM']['AutoLinkModule'],'Z')
    def test_interactive_install_saves_confirmed_admin_password_without_printing_it(self):
        wizard=load_wizard()
        chosen='Test only! percent%=abc'
        files={}
        generate=wizard.generate
        def capture(**options):
            files.update(generate(**options))
            return files
        terminal=io.StringIO('INSTALL ON FRESH VM\n')
        terminal.isatty=lambda: True
        out=io.StringIO()
        with patch('sys.stdin',terminal), patch('sys.stdout',out), patch('sys.stderr',out), \
                patch.dict(os.environ,{},clear=True), \
                patch.object(wizard,'assert_fresh'), patch.object(wizard.socket,'socket'), \
                patch.object(wizard,'ensure_prerequisites'), \
                patch.object(wizard,'generate',side_effect=capture), \
                patch.object(wizard.tempfile,'TemporaryDirectory',side_effect=RuntimeError('stop before build')), \
                patch('getpass.getpass',side_effect=['',chosen+'#',chosen+';',chosen,'does not match',chosen,chosen]) as hidden:
            with self.assertRaisesRegex(RuntimeError,'stop before build'):
                wizard.install({'callsign':'URF999','url':'http://localhost/','protocols':('M17',)})
        with tempfile.TemporaryDirectory() as directory:
            ini=pathlib.Path(directory)/'urfd.ini'
            wizard.write_new(ini,files['urfd.ini'])
            self.assertEqual(ini.stat().st_mode&0o777,0o600)
            values=runpy.run_path(str(ROOT/'supervisor'/'activation-engine.py'))['values'](ini.read_bytes())
        self.assertTrue(values[('Admin','Password')]==[chosen],'INI did not preserve the chosen Admin password')
        self.assertEqual(values[('Admin','User')],['admin'])
        self.assertEqual(hidden.call_count,7)
        self.assertIn('do not match',out.getvalue())
        self.assertNotIn(chosen,out.getvalue())
    def test_interactive_install_refuses_password_input_if_echo_cannot_be_disabled(self):
        wizard=load_wizard()
        terminal=io.StringIO('INSTALL ON FRESH VM\n')
        terminal.isatty=lambda: True
        def unsafe_prompt(*args):
            warnings.warn('echo unavailable',getpass.GetPassWarning)
            self.fail('Password entry must stop before reading echoed input')
        with patch('sys.stdin',terminal), patch.dict(os.environ,{},clear=True), patch.object(wizard,'assert_fresh'), \
                patch.object(wizard,'generate') as generate, patch('getpass.getpass',side_effect=unsafe_prompt):
            with self.assertRaisesRegex(RuntimeError,'Cannot read .* without echo'):
                wizard.install({'protocols':()})
        generate.assert_not_called()
    def test_cancelled_interactive_install_does_not_ask_for_admin_password(self):
        wizard=load_wizard()
        terminal=io.StringIO('no\n')
        terminal.isatty=lambda: True
        with patch('sys.stdin',terminal), patch.object(wizard,'assert_fresh'), \
                patch.object(wizard,'generate') as generate, patch('getpass.getpass') as hidden:
            wizard.install({'protocols':()})
        generate.assert_not_called()
        hidden.assert_not_called()
    def test_piped_install_still_generates_password_without_extra_input(self):
        wizard=load_wizard()
        with patch('sys.stdin',io.StringIO('INSTALL ON FRESH VM\n')), patch.object(wizard,'assert_fresh'), \
                patch.object(wizard,'ensure_prerequisites'), \
                patch.object(wizard.socket,'socket'), patch('getpass.getpass') as hidden, \
                patch('configure.secrets.token_hex',wraps=secrets.token_hex) as random, \
                patch.object(wizard.tempfile,'TemporaryDirectory',side_effect=RuntimeError('stop before build')):
            with self.assertRaisesRegex(RuntimeError,'stop before build'):
                wizard.install({'callsign':'URF999','url':'http://localhost/','protocols':('M17',)})
        random.assert_called_once_with(24)
        hidden.assert_not_called()
    def test_certbot_setup_runs_only_after_confirming_an_https_install(self):
        from unittest.mock import patch
        wizard=load_wizard()
        https=('reflector.example.com','operator@example.com')
        for tls, confirmation, expected in ((https,'no',[]), (https,'INSTALL ON FRESH VM',['confirm','packages','certbot','build']),
                                            (None,'INSTALL ON FRESH VM',['confirm','packages','build'])):
            with self.subTest(https=bool(tls),confirmation=confirmation):
                steps=[]
                def confirm(_):
                    if confirmation=='INSTALL ON FRESH VM': steps.append('confirm')
                    return confirmation
                def stop_before_build(*args, **kwargs):
                    steps.append('build')
                    raise RuntimeError('build intentionally stopped')
                with patch('builtins.input', side_effect=confirm), patch('sys.stdin',io.StringIO()), \
                        patch.object(wizard,'assert_fresh'), \
                        patch.object(wizard,'ensure_prerequisites',side_effect=lambda **_: steps.append('packages')), \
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
                answers='bad\n'+choice+'\n\nURF999\nA\nM17\n'
                if https: answers+='reflector.example.com\nadmin@example.com\n'
                if public: answers+='8.8.4.4\n'
                stream=StringIO(answers); stream.isatty=lambda: True
                with patch('sys.stdin',stream),patch('sys.stdout',new_callable=StringIO) as output, \
                        patch.dict(os.environ,{},clear=True), \
                        patch.object(wizard.os,'geteuid',return_value=0),patch.object(wizard,'assert_fresh'), \
                        patch.object(wizard,'install') as install:
                    wizard.main([])
                install.assert_called_once()
                options, tls=install.call_args.args
                self.assertEqual(bool(tls),https)
                self.assertEqual(options.get('bind')=='0.0.0.0',public)
                self.assertIn('Choose',output.getvalue())
                self.assertIn('Enable signed software updates from Admin? [no]',output.getvalue())
                self.assertEqual('HTTPS dependency: certbot' in output.getvalue(),https)
    def test_menu_elevates_only_after_install_selection(self):
        from unittest.mock import patch
        from io import StringIO
        wizard=load_wizard()
        for answers, expected_flags in [('0\n',None),('5\nURF999\nA\nM17\nno\n',None),('4\n\n',['--install','--https','--public-radio'])]:
            with self.subTest(answers=answers):
                stream=StringIO(answers); stream.isatty=lambda: True
                with patch('sys.stdin',stream), patch('sys.stdout',new_callable=StringIO), \
                        patch.dict(os.environ,{},clear=True), \
                        patch.object(wizard.os,'geteuid',return_value=1000), \
                        patch.object(wizard,'elevate_install',return_value=0) as escalate, patch.object(wizard,'assert_fresh') as preflight, \
                        patch.object(wizard,'install') as install, patch.object(wizard,'preview') as preview:
                    wizard.main([])
                preflight.assert_not_called(); install.assert_not_called(); preview.assert_not_called()
                if expected_flags:
                    escalate.assert_called_once_with(expected_flags)
                else:
                    escalate.assert_not_called()
    def test_interactive_fresh_install_enrolls_from_the_menu_without_flags(self):
        wizard=load_wizard()
        revision='a'*40
        stream=io.StringIO('4\nwrong\nyes\n')
        import sys
        source = MagicMock(current_revision=MagicMock(return_value=revision))
        with patch.dict(os.environ,{},clear=True), patch.dict(sys.modules,{'fresh_update_source':source}), patch.object(stream,'isatty',return_value=True), patch('sys.stdin',stream), patch('sys.stdout',new_callable=io.StringIO) as output, patch.object(os,'geteuid',return_value=1000), patch.object(wizard,'elevate_install',return_value=0) as elevate, patch.object(wizard,'install') as install:
            self.assertIsNone(wizard.main([]))
        elevate.assert_called_once_with(['--install','--https','--public-radio','--approved-update-installed='+revision,f'--approved-update-signing-key={pathlib.Path(wizard.__file__).resolve().with_name("update-publisher.pub")}','--approved-update-fingerprint=SHA256:pP1tA9wp+lzQV9l6Ks2x87AJCUoRBgemzwyUEO6sryo','--enable-approved-update-timer'])
        install.assert_not_called()
        self.assertIn('Enable signed software updates from Admin? [no]',output.getvalue())

    def test_direct_sudo_install_does_not_prompt_on_a_possibly_recorded_terminal(self):
        wizard=load_wizard()
        terminal=io.StringIO()
        terminal.isatty=lambda: True
        with patch('sys.stdin',terminal), patch.dict(os.environ,{'SUDO_UID':'1000'}), \
                patch.object(wizard,'assert_fresh') as fresh, patch.object(wizard,'collect') as collect, \
                patch('getpass.getpass') as hidden:
            with self.assertRaisesRegex(RuntimeError,'without sudo'):
                wizard.main(['--install'])
        fresh.assert_not_called()
        collect.assert_not_called()
        hidden.assert_not_called()
    def test_elevation_sends_admin_password_only_to_root_peer(self):
        wizard=load_wizard()
        chosen='Synthetic relay value!'
        listener=MagicMock()
        untrusted, root=MagicMock(), MagicMock()
        listener.accept.side_effect=[(untrusted,None),(root,None)]
        child=MagicMock()
        child.poll.return_value=None
        child.wait.return_value=0
        with patch.object(wizard,'choose_admin_password',return_value=chosen), \
                patch.object(wizard,'peer_uid',side_effect=[999,0]), \
                patch.object(wizard.socket,'socket') as channel, \
                patch.object(wizard.subprocess,'Popen',return_value=child) as sudo:
            channel.return_value.__enter__.return_value=listener
            self.assertEqual(wizard.elevate_install(['--install','--https']),0)
        untrusted.sendall.assert_not_called()
        root.sendall.assert_called_once_with(chosen.encode('ascii'))
        command,=sudo.call_args.args
        self.assertEqual(sudo.call_args.kwargs,{})
        self.assertEqual(command[:3],['/usr/bin/sudo','--','/usr/bin/python3'])
        self.assertEqual(command[4:7],['--install','--https','--admin-password-socket'])
        self.assertNotIn(chosen,' '.join(command))
    def test_interrupt_after_handoff_is_forwarded_and_child_is_waited_for(self):
        wizard=load_wizard()
        peer, child=MagicMock(), MagicMock()
        child.poll.return_value=None
        child.wait.side_effect=[KeyboardInterrupt(),KeyboardInterrupt(),130]
        with patch.object(wizard,'choose_admin_password',return_value='Synthetic relay value!'), \
                patch.object(wizard,'peer_uid',return_value=0), patch.object(wizard.socket,'socket') as channel, \
                patch.object(wizard.subprocess,'Popen',return_value=child):
            listener=channel.return_value.__enter__.return_value
            listener.accept.return_value=(peer,None)
            self.assertEqual(wizard.elevate_install(['--install']),130)
        peer.sendall.assert_called_once()
        child.send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(child.wait.call_count,3)
    def test_receive_admin_password_checks_sudo_caller_before_reading(self):
        wizard=load_wizard()
        name='urfd-admin-'+'0'*32
        value=b'Synthetic relay value!'
        with patch.dict(os.environ,{'SUDO_UID':'1000'}), patch.object(wizard.os,'geteuid',return_value=0), \
                patch.object(wizard.socket,'socket') as channel, patch.object(wizard,'peer_uid',side_effect=[999,1000]):
            peer=channel.return_value.__enter__.return_value
            with self.assertRaisesRegex(RuntimeError,'Wrong peer'):
                wizard.receive_admin_password(name)
            peer.recv.assert_not_called()
            peer.recv.return_value=value
            self.assertTrue(wizard.receive_admin_password(name)==value.decode('ascii'))
if __name__=='__main__': unittest.main(verbosity=2)
