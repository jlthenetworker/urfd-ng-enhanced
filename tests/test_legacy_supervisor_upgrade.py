"""Scratch-only native files and simulated systemd; run with unshare -Ur."""
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'installer'))
import approved_update_lighttpd as lighttpd
import maintenance as m
import wizard as w


@unittest.skipUnless(os.geteuid() == 0, 'root ownership requires unshare -Ur')
class LegacySupervisorTests(unittest.TestCase):
    def setUp(self):
        import legacy_supervisor_upgrade as upgrade
        self.upgrade = upgrade
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        stack.callback(os.umask, os.umask(0o077))
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cwd = Path.cwd()
        os.chdir(self.root)
        stack.callback(os.chdir, cwd)
        safe_parents = m.safe_parents
        stack.enter_context(patch.object(m, 'safe_parents', side_effect=lambda p: safe_parents(p.relative_to(self.root))))
        for mod, name, dest in (
            (w, 'DATA', 'etc/urfd-ng'), (w, 'STATE', 'var/urf-config-supervisor'),
            (w, 'BIN', 'bin/urfd-ng'), (w, 'SUP', 'sbin/urf-config-supervisor'),
            (w, 'UNITDIR', 'etc/systemd/system'), (lighttpd, 'WEB', 'var/www/html/urf'),
            (lighttpd, 'PROC', 'proc'), (m, 'MANIFEST', 'var/urf-config-supervisor/install-manifest.json'),
        ):
            stack.enter_context(patch.object(mod, name, self.root / dest))
        self.ini = w.DATA / 'urfd.ini'
        self.marker = w.DATA / 'urfd.ini.activation-enabled'
        self.policy = w.STATE / 'health-policy.json'
        self.health = w.STATE / 'health.json'
        self.engine = w.STATE / 'activation-engine.py'
        self.super_unit = w.UNITDIR / w.UNITS[2]
        self.ref_unit = w.UNITDIR / w.UNITS[0]
        self.put(self.ini, b'[Transcoder]\nPort=0\n[MMDVMClient]\nEnable=false\n')
        self.put(w.BIN, b'operator reflector', 0o755)
        self.put(w.SUP, (ROOT / 'supervisor/urf-config-supervisor.py').read_bytes(), 0o755)
        self.put(self.super_unit, (ROOT / 'supervisor/urf-config-supervisor.service').read_bytes(), 0o644)
        self.put(self.engine, (ROOT / 'supervisor/activation-engine.py').read_bytes())
        self.put(self.ref_unit, f'[Service]\nType=simple\nExecStart={w.BIN} {self.ini}\n'.encode(), 0o644)
        for name in lighttpd.tx.DASHBOARD:
            self.put(lighttpd.WEB / name, b'operator dashboard', 0o644)
        self.pids = {lighttpd.REFLECTOR: 102, lighttpd.OTHER_UNITS[0]: 103, w.UNITS[2]: 104}
        self.calls = []
        self.overrides = {}
        self.manager_env = ['LANG=C.UTF-8']
        self.supervisor_env = b'LANG=C.UTF-8\0'
        self.sample_new = True
        self.process(lighttpd.REFLECTOR)
        self.process(w.UNITS[2])
        stack.enter_context(patch.object(lighttpd.subprocess, 'run', side_effect=self.systemd))

    def put(self, path, data, mode=0o600):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)

    def process(self, unit):
        pid = self.pids[unit]
        base = lighttpd.PROC / str(pid)
        if unit == w.UNITS[2]:
            interpreter = Path('/usr/bin/python3')
            command = [interpreter, w.SUP]
            self.put(base / 'environ', self.supervisor_env, 0o400)
        else:
            interpreter = w.BIN
            command = [w.BIN, self.ini]
        self.put(base / 'cmdline', b''.join(os.fsencode(p) + b'\0' for p in command), 0o400)
        (base / 'exe').symlink_to(interpreter)
        rate = os.sysconf('SC_CLK_TCK')
        time.sleep(1 / rate)
        born = time.clock_gettime_ns(time.CLOCK_BOOTTIME) * rate // 1_000_000_000
        self.put(base / 'stat', f'{pid} (fixture) S {"0 " * 18}{born} 0\n'.encode(), 0o400)

    def sample(self, *, healthy=True):
        armed = self.marker.exists() and self.policy.exists() and json.loads(self.policy.read_bytes())['activation_allowed']
        self.put(self.health, json.dumps({'pid': self.pids[lighttpd.REFLECTOR], 'healthy': healthy,
                                          'activation_enabled': armed, 'timestamp': time.time(),
                                          'mode': 'distribution-activation' if armed else
                                          'distribution-review-monitor'}).encode())

    def systemd(self, argv, **_):
        if argv[0] == '/usr/bin/busctl':
            interface, *names = argv[6:]
            if interface.endswith('.Manager'):
                self.assertEqual(names, ['Environment'])
                props = {'Environment': ('as', self.manager_env)}
            else:
                self.assertEqual(interface, 'org.freedesktop.systemd1.Service')
                props = {'Environment': ('as', []), 'EnvironmentFiles': ('a(sb)', []),
                         'PassEnvironment': ('as', []), 'UnsetEnvironment': ('as', []), 'PAMName': ('s', '')}
                props.update(self.overrides.get(w.UNITS[2], {}))
            return subprocess.CompletedProcess(argv, 0, stdout=''.join(
                json.dumps({'type': props[name][0], 'data': props[name][1]}) + '\n' for name in names))
        action, unit = argv[2], argv[-1]
        if action != 'show':
            self.assertEqual(unit, w.UNITS[2])
            self.assertIn('--job-mode=ignore-dependencies', argv)
            self.calls.append(action)
            if action == 'stop':
                self.pids[unit] = 0
            elif action == 'start':
                self.pids[unit] = 200 + len(self.calls)
                self.process(unit)
                if self.sample_new:
                    self.sample()
            else:
                self.fail(f'Unexpected action: {action}')
            return subprocess.CompletedProcess(argv, 0)
        pid = self.pids.get(unit, 0)
        props = {'Id': unit, 'LoadState': 'loaded' if unit in self.pids else 'not-found',
                 'ActiveState': 'active' if pid else 'inactive', 'SubState': 'running' if pid else 'dead',
                 'MainPID': str(pid), 'InvocationID': f'{pid:032x}', 'Job': '0', 'ControlPID': '0',
                 'ControlGroup': '/system.slice/' + unit if pid else ''}
        if unit in (lighttpd.REFLECTOR, w.UNITS[2]):
            supervisor = unit == w.UNITS[2]
            binary = w.SUP if supervisor else w.BIN
            command = str(w.SUP) if supervisor else f'{w.BIN} {self.ini}'
            start = (f'{{ path={binary} ; argv[]={command} ; FLAG ; '
                     f'start_time=[n/a] ; stop_time=[n/a] ; pid={pid} ; code=(null) ; status=0/0 }}')
            props.update(lighttpd.REFLECTOR_DEFAULT_PROPERTIES)
            props.update({'FragmentPath': str(self.super_unit if supervisor else self.ref_unit),
                          'ProtectHome': 'yes' if supervisor else 'no',
                          'ExecStart': start.replace('FLAG', 'ignore_errors=no'),
                          'ExecStartEx': start.replace('FLAG', 'flags='),
                          'Restart': 'on-failure' if supervisor else 'no',
                          'Requires': 'system.slice sysinit.target', 'WantedBy': 'multi-user.target',
                          'Conflicts': 'shutdown.target', 'ConflictedBy': 'shutdown.target',
                          'After': 'basic.target system.slice sysinit.target urfd-ng.service' if supervisor else '',
                          'UnitFileState': 'enabled'})
            props.update(self.overrides.get(unit, {}))
        keys = argv[argv.index('--property') + 1].split(',')
        return subprocess.CompletedProcess(argv, 0, stdout=''.join(
            f'{key}={props.get(key, "")}\n' for key in keys if key not in lighttpd.REFLECTOR_HOOK_PROPERTIES
            or props.get(key)))

    def test_prepare_is_read_only_for_healthy_supported_monitor(self):
        self.put(self.policy, b'{"required_transcoder_sessions":0,"required_bridge_names":[],"activation_allowed":false}')
        self.sample()
        before = set(self.root.rglob('*'))
        self.assertIsNone(self.upgrade.prepare())
        self.assertEqual(set(self.root.rglob('*')), before)
        self.assertEqual(self.calls, [])

    def test_monitor_report_must_postdate_the_current_operator_policy(self):
        self.sample()
        self.put(self.policy, b'{"required_transcoder_sessions":0,"required_bridge_names":[],"activation_allowed":false}')
        with self.assertRaisesRegex(self.upgrade.Refused, 'fresh healthy supervisor'):
            self.upgrade.prepare()
        self.assertEqual(self.calls, [])

    def test_confirmed_migration_checkpoints_before_stopping_only_supervisor(self):
        self.put(self.marker, b'production-v1\n')
        baseline = {p: (m._file_stamp(p.stat()), p.read_bytes()) for p in
                    (self.ini, w.BIN, w.SUP, self.engine, self.super_unit, self.ref_unit, lighttpd.WEB / 'index.html')}
        before = set(self.root.rglob('*'))
        plan = self.upgrade.prepare()
        self.assertTrue(plan.removes_marker and plan.creates_policy)
        self.assertEqual(set(self.root.rglob('*')), before)
        saved = []
        checkpoint = w.STATE / self.upgrade.ATTEMPT

        def check(argv, **kwargs):
            if argv[2] == 'stop':
                value = json.loads(checkpoint.read_bytes())
                backup = w.STATE / value['backup']
                saved.append(backup)
                self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
                self.assertEqual(checkpoint.stat().st_mode & 0o777, 0o600)
                self.assertEqual((backup / self.marker.name).read_bytes(), self.marker.read_bytes())
                self.assertTrue((backup / 'inventory.json').exists())
                # Ubuntu can reorder dependency names when the unit is reloaded after stop.
                self.overrides[w.UNITS[2]] = {'After': 'urfd-ng.service sysinit.target basic.target system.slice'}
            return self.systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=check):
            result = self.upgrade.run(plan)
        self.assertEqual(saved, [result])
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertFalse(self.marker.exists() or checkpoint.exists())
        self.assertEqual(json.loads(self.policy.read_bytes()), {'activation_allowed': False,
                         'required_bridge_names': [], 'required_transcoder_sessions': 0})
        self.assertEqual(self.policy.stat().st_mode & 0o777, 0o600)
        self.assertEqual({p: (m._file_stamp(p.stat()), p.read_bytes()) for p in baseline}, baseline)
        self.assertIsNone(self.upgrade.prepare())

    def test_lifecycle_still_detects_dependency_membership_drift(self):
        plan = self.upgrade.prepare()
        self.overrides[w.UNITS[2]] = {'After': 'system.slice sysinit.target urfd-ng.service'}
        with self.assertRaisesRegex(self.upgrade.Refused, 'Supervisor lifecycle contract'):
            self.upgrade._service_state(plan)
        self.assertEqual(self.calls, [])

    def test_policy_retains_health_requirements_and_non_activation_literals(self):
        ini = b'[Transcoder]\nPort=10100\n[MMDVMClient.connected]\nEnable=true\n'
        self.put(self.ini, ini)
        raw = (b'{\n "required_bridge_names": ["connected"], "required_transcoder_sessions": 2, '
               b'"nested": {"activation_allowed":true,"precision":1.00000000000000000001},'
               b'"activation_\\u0061llowed": true\n}\n')
        self.put(self.policy, raw)
        result = self.upgrade.run(self.upgrade.prepare())
        self.assertEqual((result / self.policy.name).read_bytes(), raw)
        self.assertEqual(self.policy.read_bytes(), raw.replace(b'\\u0061llowed": true', b'\\u0061llowed": false'))
        self.assertEqual(self.ini.read_bytes(), ini)

    def test_missing_policy_does_not_infer_active_bridge_or_transcoder_requirements(self):
        for ini in (b'[Transcoder]\nPort=10100\n',
                    b'[Transcoder]\nPort=0\n[MMDVMClient]\nEnable=true\n',
                    b'[Transcoder]\nPort=0\n[MMDVMClient2]\nEnable=on\n',
                    b'[Transcoder]\nPort=0\n[MMDVMClient.named] # enabled by default\nMasterAddress=fixture\n',
                    b'[Transcoder]\nPort=0\n[DCSClient]\nEnable=false\nEnable=true\n',
                    b'[Transcoder]\nPort=0\n[BrandMeister]\nEnable=true\n'):
            with self.subTest(ini=ini):
                self.put(self.ini, ini)
                with self.assertRaisesRegex(self.upgrade.Refused, 'Existing health policy required'):
                    self.upgrade.prepare()
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.calls, [])

    def test_marker_payload_and_pending_state_are_not_guessed_or_cleared(self):
        self.put(self.marker, b'experimental-marker\n')
        with self.assertRaisesRegex(self.upgrade.Refused, 'Unknown legacy activation marker'):
            self.upgrade.prepare()
        self.assertEqual(self.marker.read_bytes(), b'experimental-marker\n')
        self.put(self.marker, b'production-v1\n')
        for path in (w.DATA / 'urfd.ini.general-draft.json', w.DATA / 'urfd.ini.activation-request.json',
                     w.DATA / 'urfd.ini.activation-transaction.json', w.STATE / 'transaction.json',
                     w.STATE / self.upgrade.ATTEMPT):
            with self.subTest(path=path.name):
                path.symlink_to(self.root / 'nonexistent')
                with self.assertRaises(self.upgrade.Refused):
                    self.upgrade.prepare()
                self.assertTrue(path.is_symlink())
                path.unlink()
        self.assertEqual(self.calls, [])

    def test_unknown_supervisor_or_engine_is_refused(self):
        for path in (w.SUP, self.engine):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(b'operator-managed unknown version')
                with self.assertRaisesRegex(self.upgrade.Refused, 'does not match the reviewed monitor'):
                    self.upgrade.prepare()
                self.assertEqual(path.read_bytes(), b'operator-managed unknown version')
                path.write_bytes(original)
        self.assertEqual(self.calls, [])

    def test_prepare_refuses_engine_cache_without_touching_it(self):
        cache = self.engine.parent / '__pycache__' / 'activation-engine.cpython-311.opt-1.pyc'
        self.put(cache, b'inert cache fixture; never imported')
        before = set(self.root.rglob('*'))
        with self.assertRaisesRegex(self.upgrade.Refused, 'bytecode cache'):
            self.upgrade.prepare()
        self.assertEqual(cache.read_bytes(), b'inert cache fixture; never imported')
        self.assertEqual(set(self.root.rglob('*')), before)
        self.assertEqual(self.calls, [])

    def test_migration_accepts_verified_stock_engine_cache_without_changing_it(self):
        self.put(self.marker, self.upgrade.MARKER)
        generated = py_compile.compile(str(self.engine), doraise=True, optimize=0,
                                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        assert generated is not None
        cache = Path(generated)
        before = (cache.stat().st_ino, cache.read_bytes())
        plan = self.upgrade.prepare()
        self.assertTrue(plan and plan.removes_marker)
        self.upgrade.run(plan)
        self.assertEqual((cache.stat().st_ino, cache.read_bytes()), before)
        self.assertEqual(self.calls, ['stop', 'start'])

    def test_prepare_rejects_unverified_interpreter_environment(self):
        for properties, manager, running in (
                ({'Environment': ('as', ['PYTHONPYCACHEPREFIX=/fixture/cache'])}, ['LANG=C'], b'LANG=C\0'),
                ({'EnvironmentFiles': ('a(sb)', [['/fixture/supervisor.env', False]])}, ['LANG=C'], b'LANG=C\0'),
                ({'PassEnvironment': ('as', ['PYTHONPYCACHEPREFIX'])}, ['LANG=C'], b'LANG=C\0'),
                ({}, ['PYTHONPYCACHEPREFIX=/fixture/other cache'], b'LANG=C\0'),
                ({}, ['LANG=C'], b'USER=root\0PYTHONPYCACHEPREFIX=/fixture/old-cache\0'),
                ({}, ['HOME=/fixture/operator-home'], b'LANG=C\0'),
                ({}, ['LANG=C'], b'HOME=/fixture/operator-home\0')):
            with self.subTest(properties=properties, manager=manager, running=running):
                self.overrides[w.UNITS[2]] = properties
                self.manager_env = manager
                self.put(lighttpd.PROC / str(self.pids[w.UNITS[2]]) / 'environ', running, 0o400)
                with self.assertRaisesRegex(self.upgrade.Refused, 'interpreter environment'):
                    self.upgrade.prepare()
        self.assertEqual(self.calls, [])

    def test_unknown_loaded_lifecycle_is_refused_despite_exact_fragment(self):
        for overrides in ({'ExecStop': 'foreign action'}, {'NeedDaemonReload': 'yes'},
                          {'PropagatesStopTo': 'lighttpd.service'}, {'DropInPaths': '/foreign.conf'},
                          {'ExecStartEx': 'foreign action'}):
            with self.subTest(overrides=overrides):
                self.overrides[w.UNITS[2]] = overrides
                with self.assertRaises(self.upgrade.Refused):
                    self.upgrade.prepare()
        self.assertEqual(self.calls, [])

    def test_stock_private_tmp_and_journal_ordering_is_not_an_unknown_lifecycle(self):
        self.overrides[w.UNITS[2]] = {
            'After': ('basic.target system.slice sysinit.target urfd-ng.service '
                      'systemd-journald.socket systemd-tmpfiles-setup.service tmp.mount'),
            'Wants': 'tmp.mount', 'Requires': 'system.slice sysinit.target var-tmp.mount',
            'Before': 'multi-user.target shutdown.target',
        }
        self.assertTrue(self.upgrade.prepare().creates_policy)
        self.assertEqual(self.calls, [])

    def test_confirmed_plan_ignores_reflector_dependency_order_after_reload(self):
        self.put(self.marker, b'production-v1\n')
        self.put(self.policy, b'{"activation_allowed":true,"required_bridge_names":[],"required_transcoder_sessions":0}')
        self.sample()
        plan = self.upgrade.prepare()
        before = dict(self.pids)
        # daemon-reload can reverse this list without changing the running unit.
        self.overrides[lighttpd.REFLECTOR] = {'Requires': 'sysinit.target system.slice'}
        result = self.upgrade.run(plan)
        self.assertEqual(json.loads((result / 'result.json').read_bytes()), {'result': 'monitor-only'})
        self.assertEqual(self.calls, ['stop', 'start'])
        for unit in (lighttpd.REFLECTOR, lighttpd.OTHER_UNITS[0]):
            self.assertEqual(self.pids[unit], before[unit])
        self.assertFalse(self.marker.exists())

    def test_confirmed_plan_refuses_reflector_dependency_membership_drift(self):
        plan = self.upgrade.prepare()
        # The remaining member is individually supported but the plan changed.
        self.overrides[lighttpd.REFLECTOR] = {'Requires': 'sysinit.target'}
        with self.assertRaisesRegex(self.upgrade.Refused, 'plan changed'):
            self.upgrade.run(plan)
        self.assertEqual(self.calls, [])
        self.assertFalse((w.STATE / self.upgrade.ATTEMPT).exists())

    def test_confirmed_plan_refuses_operator_input_drift_before_stop(self):
        plan = self.upgrade.prepare()
        self.put(self.ini, self.ini.read_bytes() + b'# operator edit\n')
        with self.assertRaisesRegex(self.upgrade.Refused, 'INI changed|plan changed'):
            self.upgrade.run(plan)
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.calls, [])

    def test_unchanged_approved_looking_files_do_not_prove_a_running_process_loaded_them(self):
        for file, message in ((self.ini, 'INI changed'), (w.SUP, 'Supervisor files changed')):
            with self.subTest(file=file.name):
                file.write_bytes(file.read_bytes())
                with self.assertRaisesRegex(self.upgrade.Refused, message):
                    self.upgrade.prepare()
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.calls, [])

    def test_both_native_locks_are_respected(self):
        plan = self.upgrade.prepare()
        for lock in (w.DATA / 'urfd.ini.transaction.lock', w.STATE / 'transaction.lock'):
            with self.subTest(lock=lock.name):
                self.put(lock, b'')
                with lock.open('r+b') as fd:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(self.upgrade.Refused, 'transaction is busy'):
                        self.upgrade.prepare()
                    with self.assertRaisesRegex(self.upgrade.Refused, 'transaction is busy'):
                        self.upgrade.run(plan)
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.calls, [])

    def test_stale_sample_causes_verified_rollback_to_exact_prior_policy_and_marker(self):
        raw = (b'{ "activation_allowed": true, "required_bridge_names":[], '
               b'"required_transcoder_sessions": 0, "operator": "remain" }\n')
        self.put(self.policy, raw)
        self.put(self.marker, b'production-v1\n')
        self.sample()
        # Even a healthy monitor-looking report must be fresh and from the new invocation.
        sample = json.loads(self.health.read_bytes()) | {'activation_enabled': False, 'mode': 'distribution-review-monitor'}
        self.put(self.health, json.dumps(sample).encode())
        plan = self.upgrade.prepare()
        systemd = self.systemd

        def change(argv, **kwargs):
            self.sample_new = len(self.calls) >= 3
            return systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=change), \
                patch.object(self.upgrade, 'START_TIMEOUT', 0):
            with self.assertRaisesRegex(self.upgrade.Refused, 'restored'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop', 'start', 'stop', 'start'])
        self.assertEqual(self.policy.read_bytes(), raw)
        self.assertEqual(self.marker.read_bytes(), b'production-v1\n')
        self.assertFalse((w.STATE / self.upgrade.ATTEMPT).exists())

    def assert_quiescent_failed_start_rolls_back(self, start_status):
        raw = (b'{ "activation_allowed": true, "required_bridge_names":[], '
               b'"required_transcoder_sessions": 0, "operator": "remain" }\n')
        self.put(self.policy, raw)
        self.put(self.marker, self.upgrade.MARKER)
        self.sample()
        plan = self.upgrade.prepare()
        initial = self.pids.copy()

        def change(argv, **kwargs):
            if argv[2] == 'start' and self.calls == ['stop']:
                self.assertFalse(self.marker.exists())
                self.assertIs(json.loads(self.policy.read_bytes())['activation_allowed'], False)
                self.calls.append('start')
                self.overrides[w.UNITS[2]] = {'ActiveState': 'failed', 'SubState': 'failed'}
                return subprocess.CompletedProcess(argv, start_status)
            if argv[2] == 'start':
                self.assertEqual(self.policy.read_bytes(), raw)
                self.assertEqual(self.marker.read_bytes(), self.upgrade.MARKER)
                self.overrides.clear()
            return self.systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=change):
            with self.assertRaisesRegex(self.upgrade.Refused, 'prior state restored'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop', 'start', 'start'])
        self.assertEqual(self.policy.read_bytes(), raw)
        self.assertEqual(self.marker.read_bytes(), self.upgrade.MARKER)
        self.assertNotEqual(self.pids[w.UNITS[2]], initial[w.UNITS[2]])
        for unit in (lighttpd.REFLECTOR, 'lighttpd.service'):
            self.assertEqual(self.pids[unit], initial[unit])
        report = json.loads(self.health.read_bytes())
        self.assertEqual(report['mode'], 'distribution-activation')
        self.assertIs(report['activation_enabled'], True)
        self.assertIs(report['healthy'], True)
        self.assertFalse((w.STATE / self.upgrade.ATTEMPT).exists())
        backup, = w.STATE.glob('legacy-supervisor-backup-*')
        self.assertEqual(json.loads((backup / 'result.json').read_bytes()), {'result': 'restored'})

    def test_start_error_in_exact_failed_state_restores_and_reactivates(self):
        self.assert_quiescent_failed_start_rolls_back(1)

    def test_start_reported_success_then_exact_failed_state_restores_and_reactivates(self):
        self.assert_quiescent_failed_start_rolls_back(0)

    def test_quiet_failed_state_requires_rollback_scope_and_all_quiescence_evidence(self):
        plan = self.upgrade.prepare()
        self.pids[w.UNITS[2]] = 0
        failed = {'ActiveState': 'failed', 'SubState': 'failed'}
        self.overrides[w.UNITS[2]] = failed
        with self.assertRaisesRegex(self.upgrade.Refused, 'is stopped'):
            self.upgrade._quiet(plan)
        for drift in ({'SubState': 'auto-restart'}, {'ActiveState': 'activating'},
                      {'MainPID': '1'}, {'ControlPID': '1'}, {'ControlGroup': '/system.slice/fixture'}, {'Job': '9'}):
            with self.subTest(drift=drift):
                self.overrides[w.UNITS[2]] = failed | drift
                with self.assertRaisesRegex(self.upgrade.Refused, 'is stopped'):
                    self.upgrade._quiet(plan, allow_failed=True)

    def test_unrelated_cache_directory_files_are_preserved_on_migration(self):
        unrelated = self.engine.parent / '__pycache__' / 'operator-note.txt'
        self.put(unrelated, b'keep unchanged')
        stamp = m._file_stamp(unrelated.stat())
        self.upgrade.run(self.upgrade.prepare())
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertEqual((m._file_stamp(unrelated.stat()), unrelated.read_bytes()), (stamp, b'keep unchanged'))

    def test_prepare_refuses_ambiguous_cache_directory_and_never_follows_link(self):
        cache = self.engine.parent / '__pycache__'
        cache.symlink_to(self.root / 'missing-target')
        with self.assertRaisesRegex(self.upgrade.Refused, 'bytecode cache directory'):
            self.upgrade.prepare()
        self.assertTrue(cache.is_symlink())
        self.assertEqual(self.calls, [])

    def test_cache_is_rechecked_after_policy_write_before_first_start(self):
        self.put(self.marker, self.upgrade.MARKER)
        plan = self.upgrade.prepare()
        cache = self.engine.parent / '__pycache__' / 'activation-engine.cpython-fixture.pyc'
        sync = m.fsync_dir

        def add_cache(path):
            if path == w.STATE and self.calls == ['stop'] and self.policy.exists():
                self.put(cache, b'inert fixture; never imported')
            sync(path)

        with patch.object(m, 'fsync_dir', side_effect=add_cache):
            with self.assertRaisesRegex(self.upgrade.Refused, 'inspect private recovery'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop'])
        self.assertEqual(cache.read_bytes(), b'inert fixture; never imported')
        self.assertTrue((w.STATE / self.upgrade.ATTEMPT).exists())

    def test_interpreter_environment_is_rechecked_after_failed_start_before_rollback(self):
        self.put(self.marker, self.upgrade.MARKER)
        plan = self.upgrade.prepare()

        def change(argv, **kwargs):
            if argv[2] == 'start':
                self.calls.append('start')
                self.overrides[w.UNITS[2]] = {'ActiveState': 'failed', 'SubState': 'failed'}
                self.manager_env = ['PYTHONPYCACHEPREFIX=/fixture/drifted']
                return subprocess.CompletedProcess(argv, 1)
            return self.systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=change):
            with self.assertRaisesRegex(self.upgrade.Refused, 'inspect private recovery'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertFalse(self.marker.exists())
        self.assertIs(json.loads(self.policy.read_bytes())['activation_allowed'], False)
        self.assertTrue((w.STATE / self.upgrade.ATTEMPT).exists())

    def test_rollback_does_not_overwrite_an_operator_edit_after_rename(self):
        self.put(self.marker, b'production-v1\n')
        plan = self.upgrade.prepare()
        systemd = self.systemd
        operator = b'{"operator":"unrelated edit"}'

        def change(argv, **kwargs):
            if argv[2] == 'start':
                self.put(self.policy, operator)
                self.sample_new = False
            return systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=change), \
                patch.object(self.upgrade, 'START_TIMEOUT', 0):
            with self.assertRaisesRegex(self.upgrade.Refused, 'inspect private recovery'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertEqual(self.policy.read_bytes(), operator)
        self.assertFalse(self.marker.exists())
        with self.assertRaisesRegex(self.upgrade.Refused, 'Unresolved supervisor migration'):
            self.upgrade.prepare()

    def test_stop_with_indeterminate_state_never_writes_policy_or_marker(self):
        self.put(self.marker, b'production-v1\n')
        plan = self.upgrade.prepare()
        systemd = self.systemd

        def change(argv, **kwargs):
            if argv[2] == 'stop':
                self.calls.append('stop')
                self.overrides[w.UNITS[2]] = {'ActiveState': 'deactivating', 'SubState': 'stop-sigterm', 'Job': '9'}
                return subprocess.CompletedProcess(argv, 1)
            return systemd(argv, **kwargs)

        with patch.object(lighttpd.subprocess, 'run', side_effect=change):
            with self.assertRaisesRegex(self.upgrade.Refused, 'inspect private recovery'):
                self.upgrade.run(plan)
        self.assertEqual(self.calls, ['stop'])
        self.assertEqual(self.marker.read_bytes(), b'production-v1\n')
        self.assertFalse(self.policy.exists())
        self.assertTrue((w.STATE / self.upgrade.ATTEMPT).exists())

    def test_policy_directory_sync_failure_after_rename_restores_the_renamed_inode(self):
        raw = b'{"required_transcoder_sessions":0,"required_bridge_names":[],"activation_allowed":true}\n'
        self.put(self.policy, raw)
        plan = self.upgrade.prepare()
        original = m.fsync_dir
        failed = False

        def sync(path):
            nonlocal failed
            if path == w.STATE and self.calls == ['stop'] and not failed:
                failed = True
                self.assertIs(json.loads(self.policy.read_bytes())['activation_allowed'], False)
                raise OSError('simulated policy directory fsync failure after rename')
            return original(path)

        with patch.object(m, 'fsync_dir', side_effect=sync):
            with self.assertRaisesRegex(self.upgrade.Refused, 'restored'):
                self.upgrade.run(plan)
        self.assertTrue(failed)
        self.assertEqual(self.calls, ['stop', 'start'])
        self.assertEqual(self.policy.read_bytes(), raw)
        self.assertFalse((w.STATE / self.upgrade.ATTEMPT).exists())
