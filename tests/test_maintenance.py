import sys, pathlib, tempfile, unittest, os
from unittest.mock import patch
from contextlib import ExitStack
ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'installer'))
import maintenance as m
import wizard as w

@unittest.skipUnless(os.geteuid()==0,'root ownership checks require root in disposable test environment')
class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.callback(os.umask,os.umask(0o077))
        self.root=pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cwd=os.getcwd();os.chdir(self.root);self.stack.callback(os.chdir,cwd)
        parents=m.safe_parents
        self.stack.enter_context(patch.object(m,'safe_parents',side_effect=lambda p: parents(p.relative_to(self.root))))
        for name,rel in {'DATA':'etc','STATE':'state','WEB':'web','BIN':'bin/urfd','CHECK':'bin/check','SUP':'bin/sup','NGCONF':'nginx.conf','UNITDIR':'units'}.items():self.stack.enter_context(patch.object(w,name,self.root/rel))
        self.stack.enter_context(patch.object(w.tls,'HOOK',self.root/'hook'))
        self.stack.enter_context(patch.object(m,'MANIFEST',w.STATE/'install-manifest.json'))
        for p in (w.DATA,w.STATE,w.WEB,w.BIN.parent,w.UNITDIR):p.mkdir(mode=0o700)
        for p,mode in m.targets().items():p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(b'old');p.chmod(mode)
        for p in (w.DATA/'urfd.ini',w.STATE/'health-policy.json'):p.write_bytes(b'private operator data');p.chmod(0o600)
        m.record();self.files=m.verify();self.calls=self.stack.enter_context(patch.object(m,'service'));self.check=self.stack.enter_context(patch.object(m,'health'))
        self.contract=self.stack.enter_context(patch.object(m,'require_unit_contract'))
        self.stack.enter_context(patch.object(m,'require_quiescent'))
    def payload(self):return {p:b'new' for p in self.files if p in (w.BIN,w.CHECK,w.SUP,w.STATE/'activation-engine.py') or w.WEB in p.parents}
    def test_update(self):
        with m.locked():m.update(self.files,self.payload())
        self.assertEqual(w.BIN.read_bytes(),b'new');self.assertEqual((w.DATA/'urfd.ini').read_bytes(),b'private operator data');m.verify()
    def test_rollback(self):
        self.check.side_effect=[RuntimeError('injected'),None]
        with self.assertRaisesRegex(RuntimeError,'injected'):
            with m.locked():m.update(self.files,self.payload())
        self.assertEqual(w.BIN.read_bytes(),b'old');m.verify()
    def test_loaded_contract_change_while_stopping_refuses_legacy_update_and_rollback(self):
        def check_contract():
            if self.calls.called:
                raise RuntimeError('manager state unknown')
        self.contract.side_effect=check_contract
        with self.assertRaises(RuntimeError):
            with m.locked():m.update(self.files,self.payload())
        self.assertEqual([call.args[0] for call in self.calls.call_args_list],['stop'])
        self.assertEqual(w.BIN.read_bytes(),b'old');m.verify()
    def test_uninstall(self):
        m.uninstall(self.files);self.assertFalse(w.BIN.exists());self.assertFalse(m.MANIFEST.exists());self.assertTrue((w.DATA/'urfd.ini').exists());self.assertTrue(list(w.STATE.glob('maintenance-backup-*')))
    def test_loaded_contract_refusal_blocks_legacy_uninstall_before_disabling(self):
        self.contract.side_effect=RuntimeError('manager state unknown')
        with self.assertRaises(RuntimeError):m.uninstall(self.files)
        self.calls.assert_not_called();m.verify()
    def test_changed_file(self):
        w.BIN.write_bytes(b'changed')
        with self.assertRaises(RuntimeError):m.verify()
    def test_draft(self):
        (w.DATA/'urfd.ini.general-draft.json').touch()
        with self.assertRaises(RuntimeError):
            with m.locked():self.fail('lock should refuse draft')
    def test_busy(self):
        with m.locked():
            with self.assertRaises(BlockingIOError):
                with m.locked():self.fail('lock should refuse contention')
    def test_incomplete_supervisor_migration_blocks_ordinary_maintenance(self):
        journal = w.STATE / 'legacy-supervisor-migration.json'
        journal.touch()
        with self.assertRaisesRegex(RuntimeError, 'supervisor migration'):
            with m.locked():self.fail('lock should refuse an unfinished supervisor migration')
        self.assertTrue(journal.is_file())
    def test_symlink(self):
        w.BIN.unlink();w.BIN.symlink_to(w.CHECK)
        with self.assertRaises(RuntimeError):m.verify()
    def test_uninstall_rollback(self):
        self.calls.side_effect=[None,RuntimeError('injected'),None,None]
        with self.assertRaises(RuntimeError):m.uninstall(self.files)
        m.verify()
if __name__=='__main__':unittest.main(verbosity=2)
