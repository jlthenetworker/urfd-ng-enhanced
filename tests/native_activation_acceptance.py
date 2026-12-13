#!/usr/bin/env python3
"""Run only on a disposable GitHub-hosted loopback review installation."""
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import fcntl
import os
import socket
import string
import subprocess
import time
from pathlib import Path

INI = Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE = Path('/var/lib/urf-config-supervisor')
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path), loader=SourceFileLoader(name, str(path)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def require(value, message):
    if not value:
        raise RuntimeError(message)

def main():
    require(os.geteuid() == 0 and os.environ.get('GITHUB_ACTIONS') == 'true'
            and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted',
            'Disposable GitHub-hosted runner only')
    m = load('engine', STATE/'activation-engine.py')
    runner = load('runner', '/usr/local/sbin/urf-config-supervisor')
    original = m.private(INI)
    policy_path = STATE/'health-policy.json'
    original_policy = m.private(policy_path)
    policy = json.loads(original_policy)
    v = m.values(original)
    require(v.get(('Names','Callsign')) == ['URF999'] and
            v.get(('IP Addresses','IPv4Binding')) == ['127.0.0.1'] and
            v.get(('Modules','Modules')) == ['ABC'] and
            policy.get('activation_allowed') is False, 'Unexpected test installation')
    def path(s): return Path(str(INI)+s)
    marker = path('.activation-enabled')
    draft = path('.general-draft.json')
    queue = path('.activation-request.json')
    journal = path('.activation-transaction.json')
    history = path('.activation-history.json')
    require(not any(os.path.lexists(p) for p in (marker,draft,queue,journal,history)), 'Unexpected existing transaction state')
    def svc(*args):
        subprocess.run(['systemctl',*args], check=True, timeout=120)
    def api(command, **kw):
        current = m.values(m.private(INI))
        def raw(payload):
            with socket.create_connection(('127.0.0.1',10101), timeout=30) as sock:
                sock.sendall((json.dumps(payload)+'\n').encode())
                with sock.makefile('rb') as f: return json.loads(f.readline(4*1024*1024))
        auth = raw({'cmd':'auth','user':current[('Admin','User')][0],
                    'password':current[('Admin','Password')][0]})
        require(auth.get('status') == 'ok' and auth.get('token'), 'Admin authentication failed')
        return raw({'cmd':command,'token':auth['token'],**kw})
    def stage(section,key,value):
        rev = m.sha(m.private(INI))
        changes = [{'section':section,'key':key,'value':value}]
        state = api('general_config_list')
        require(state.get('status') == 'ok' and state.get('revision') == rev, 'Saved configuration inventory mismatch')
        validate = api('general_config_edit',action='validate',revision=rev,changes=changes)
        require(validate.get('status') == 'ok', 'Native validate failed: '+str(validate.get('message','')))
        staged = api('general_config_edit',action='stage',revision=rev,draft_revision=state['draft_revision'],changes=changes)
        require(staged.get('status') == 'ok', 'Native stage failed: '+str(staged.get('message','')))
        require(m.sha(m.private(INI)) == rev, 'Stage changed active INI')
        review = api('general_config_activation',action='review')
        require(review.get('status')=='ok' and review.get('revision')==rev, 'Activation review failed')
        require(review.get('draft_revision')==staged.get('draft_revision')==m.sha(m.private(draft)), 'Draft revision mismatch')
        args = {'action':'activate','revision':rev,'draft_revision':review['draft_revision']}
        require(api('general_config_activation',**args,confirmation='WRONG').get('status')!='ok' and not queue.exists(),'Missing confirmation accepted')
        bad = dict(args,draft_revision='invalid')
        require(api('general_config_activation',**bad,confirmation='RESTART').get('status')!='ok' and not queue.exists(),'Stale draft accepted')
        response=api('general_config_activation',**args,confirmation='RESTART')
        require(response.get('status')=='ok','Activation request failed')
        require(json.loads(m.private(queue))=={'revision':rev,'draft_revision':review['draft_revision']},'Unexpected queue contents')
        return review['draft_revision']
    def result(expected):
        require(not queue.exists() and not journal.exists(), 'Transaction did not finish')
        require(json.loads(m.private(history))[-1]['result'] == expected, 'Unexpected transaction result')
        require(runner.verify_admin(m,m.private(INI),policy), 'Authenticated runtime mismatch')
    def run_engine(factory=None):
        e = m.Engine(INI,STATE,factory or runner.VerifiedService(m,policy))
        try: e.activate()
        finally: e.close()
    # Stop the background supervisor so fault injection and queue ownership are deterministic.
    svc('stop','urf-config-supervisor.service')
    try:
        require(api('general_config_activation',action='status').get('status') != 'ok',
                'Default gate unexpectedly open')
        m.atomic(marker,b'production-v1\n')
        require(api('general_config_activation',action='status').get('status') != 'ok',
                'Marker alone opened gate')
        m.remove(marker)
        policy['activation_allowed'] = True
        m.dump(policy_path,policy)
        require(api('general_config_activation',action='status').get('status') != 'ok',
                'Policy alone opened gate')
        m.atomic(marker,b'production-v1\n')
        require(api('general_config_activation',action='status').get('status') == 'ok',
                'Authorized activation gate did not open')
        print('[PASS] Default-off and dual authorization gates',flush=True)
        initial_pid=m.pid()
        draft_revision = stage('Modules','Modules',string.ascii_uppercase)
        require(api('general_config_edit',action='discard',revision=m.sha(original),draft_revision=draft_revision).get('code')=='activation_busy','Queued activation did not block edit')
        svc('start','urf-config-supervisor.service')
        m.wait(lambda: not queue.exists() and not journal.exists() and not draft.exists(),180)
        result('ACTIVATED')
        svc('stop','urf-config-supervisor.service')
        require(m.pid()!=initial_pid and len(m.expected_modules(m.private(INI)))==26,'All-module restart not verified')
        print('[PASS] Native C++ stage and supervisor activation of all 26 modules',flush=True)
        stage('Modules','Modules','ABC')
        run_engine()
        result('ACTIVATED')
        require(m.private(INI)==original,'Module removal failed to restore exact baseline')
        print('[PASS] Native removal and authenticated permissions',flush=True)
        lock=path('.transaction.lock')
        with lock.open('rb') as held:
            fcntl.flock(held,fcntl.LOCK_EX|fcntl.LOCK_NB)
            require(api('general_config_edit',action='discard',revision=m.sha(original),draft_revision='').get('code')=='activation_busy','Concurrent writer bypassed lock')
        print('[PASS] Concurrent configuration mutation blocked by transaction lock',flush=True)
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as occupied:
            occupied.bind(('127.0.0.1',0))
            target=occupied.getsockname()[1]
            stage('M17','Port',str(target))
            old_pid=m.pid()
            run_engine()
            result('REJECTED')
            require(m.pid()==old_pid and m.private(INI)==original and draft.exists(),'Occupied port changed service')
        print('[PASS] Occupied port rejected without restart',flush=True)
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as free:
            free.bind(('127.0.0.1',0))
            target=free.getsockname()[1]
        stage('M17','Port',str(target))
        class FailOnce(runner.VerifiedService):
            failed=False
            def ready(self,b):
                super().ready(b)
                if not self.failed:
                    self.failed=True
                    raise RuntimeError('Injected post-start health failure')
        run_engine(FailOnce(m,policy))
        result('ROLLED BACK')
        require(m.private(INI)==original and draft.exists(),'Rollback did not restore exact INI')
        print('[PASS] Real stop/start with injected health failure and exact rollback',flush=True)
        stage('M17','Port',str(target))
        class InterruptOnce(runner.VerifiedService):
            def start(self):
                super().start()
                raise KeyboardInterrupt()
        try:
            run_engine(InterruptOnce(m,policy))
        except KeyboardInterrupt:
            pass
        else:
            raise RuntimeError('Interruption injection did not occur')
        require(journal.exists(),'Durable journal missing')
        e=m.Engine(INI,STATE,runner.VerifiedService(m,policy))
        try: e.recover()
        finally: e.close()
        result('ROLLED BACK')
        require(m.private(INI)==original,'Interrupted activation recovery mismatch')
        print('[PASS] Real restart interruption and journal recovery',flush=True)
    finally:
        # Restore only this disposable fixture, not an operator installation.
        svc('stop','urfd-ng.service')
        m.atomic(INI,original)
        m.atomic(policy_path,original_policy)
        for p in (marker,draft,queue,journal): m.remove(p)
        svc('start','urfd-ng.service')
        svc('start','urf-config-supervisor.service')
        m.wait(lambda: runner.cycle(m,INI,STATE).get('healthy'),120)

if __name__=='__main__': main()
