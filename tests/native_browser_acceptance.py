"""Real dashboard browser acceptance, only on disposable GitHub-hosted runner."""
import configparser
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from playwright.sync_api import sync_playwright, expect
from mmdvm_admin_browser import check_mmdvm_module_picker
from urf_peer_browser import check_urf_peer_editor
from mmdvm_client_editor_smoke import run as check_mmdvm_editor_persistence
from general_config_browser import check_general_config
from module_names_browser import check_module_names
from approved_update_browser import check_update

ROOT=Path(__file__).resolve().parents[1]
INI=Path('/usr/local/etc/urfd-ng/urfd.ini')
STATE=Path('/var/lib/urf-config-supervisor')
MARKER=Path(str(INI)+'.activation-enabled')
DRAFT=Path(str(INI)+'.general-draft.json')
QUEUE=Path(str(INI)+'.activation-request.json')
JOURNAL=Path(str(INI)+'.activation-transaction.json')
HISTORY=Path(str(INI)+'.activation-history.json')

def require(value,message):
    if not value: raise RuntimeError(message)

def control(action):
    subprocess.run([sys.executable,str(ROOT/'installer/activation_control.py'),action,'--apply'],
                   input=action.upper()+' ACTIVATION\n',text=True,check=True,timeout=30)

def wait_for(fn, message, timeout=120):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if fn():return
        time.sleep(.5)
    raise RuntimeError(message)

def reflector_pid():
    return int(subprocess.check_output(
        ['systemctl','show','urfd-ng.service','-p','MainPID','--value'],text=True,timeout=5))

def main():
    require(os.geteuid()==0 and os.environ.get('GITHUB_ACTIONS')=='true' and
            os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted','Disposable hosted runner only')
    original=INI.read_bytes()
    require(b'Callsign = URF999\n' in original and b'IPv4Binding = 127.0.0.1\n' in original and
            b'Modules = ABC\n' in original,'Unexpected fixture')
    require(not any(os.path.lexists(p) for p in (MARKER,DRAFT,QUEUE,JOURNAL)),'Unexpected transaction state')
    check_mmdvm_editor_persistence(Path('/usr/local/bin/urfd-ng'))
    cfg=configparser.ConfigParser(interpolation=None)
    cfg.read_string(original.decode())
    try:
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'])
            check_mmdvm_module_picker(browser)
            check_urf_peer_editor(browser)
            check_general_config(browser)
            check_module_names(browser)
            check_update(browser)
            context=browser.new_context()
            page=context.new_page()
            page.set_default_timeout(30000)
            # Block non-local resource requests; no external services needed.
            page.route('**/*',lambda route: route.continue_() if route.request.url.startswith('http://127.0.0.1:8080/') else route.abort())
            page.goto('http://127.0.0.1:8080/?show=admin',wait_until='domcontentloaded')
            page.wait_for_function('window.URF && URF.state.connected')
            login=page.locator('#admin-login')
            content=page.locator('#admin-content')
            def sign_in(password):
                page.locator('#admin-user').fill(cfg['Admin']['User'])
                page.locator('#admin-password').fill(password)
                login.get_by_role('button',name='Sign in',exact=True).click()
            expect(login).to_be_visible()
            sign_in('invalid-test-password')
            expect(page.locator('#login-error')).to_contain_text('invalid')
            # AdminSocket enforces a two-second cooldown after the first bad login.
            page.wait_for_timeout(2500)
            sign_in(cfg['Admin']['Password'])
            expect(content).to_be_visible(timeout=30000)
            expect(page.locator('#admin-password')).to_have_value('')
            print('[PASS] Browser rejected incorrect password and authenticated over real WebSocket',flush=True)
            section=page.locator('#sec-general-config')
            def click(name):
                advanced=section.locator('#general-config-advanced')
                if name in ('Validate','Stage draft','Review / activate draft','Activation status') and not advanced.evaluate('(e) => e.open'):
                    advanced.locator('summary').click()
                section.get_by_role('button',name=name,exact=True).click()
            def refresh():
                # Unsaved input refresh prompt is expected after staging or reconnect.
                click('Refresh saved settings')
                modules=section.locator('details').filter(has=page.locator('summary',has_text='Modules'))
                expect(modules).to_have_count(1)
                if not modules.evaluate('(e) => e.open'): modules.locator('summary').click()
                expect(modules.get_by_role('checkbox',name='Enable module Z',exact=True)).to_be_visible()
                return modules
            dialogs=[]
            accept=[True]
            def on_dialog(d):
                dialogs.append(d.message)
                if accept[0]: d.accept()
                else: d.dismiss()
            page.on('dialog',on_dialog)

            # The legacy button restarts the saved INI even when activation is disarmed.
            previous_pid=reflector_pid()
            require(previous_pid>1,'Reflector has no active PID before legacy restart')
            page.get_by_role('button',name='Restart URFD-NG',exact=True).click()
            require(any('ALL connected users will be disconnected' in message for message in dialogs),
                    'Legacy restart did not prompt for confirmation')
            def legacy_restart_healthy():
                pid=reflector_pid()
                if pid<=1 or pid==previous_pid:return False
                health=json.loads((STATE/'health.json').read_text())
                return health['pid']==pid and health['healthy'] is True and health['activation_enabled'] is False
            wait_for(legacy_restart_healthy,'Legacy restart did not return with a new healthy PID',timeout=60)
            require(INI.read_bytes()==original and not any(os.path.lexists(p) for p in (MARKER,DRAFT,QUEUE,JOURNAL)),
                    'Legacy restart changed saved configuration or activation state')
            page.wait_for_function('window.URF && URF.state.connected',timeout=60000)
            expect(login).to_be_visible()
            sign_in(cfg['Admin']['Password'])
            expect(content).to_be_visible()
            print('[PASS] Legacy dashboard restart replaced the reflector PID and restored authenticated service',flush=True)

            control('enable')
            def history_count():
                return len(json.loads(HISTORY.read_text())) if HISTORY.exists() else 0
            def change(add):
                modules=refresh()
                z=modules.get_by_role('checkbox',name='Enable module Z',exact=True)
                expect(z).to_be_checked(checked=not add)
                if add:z.check()
                else:z.uncheck()
                click('Validate')
                expect(page.locator('#general-config-note')).to_contain_text('Candidate validated',timeout=30000)
                before=INI.read_bytes()
                click('Stage draft')
                expect(page.locator('#general-config-note')).to_contain_text('Draft saved separately')
                require(DRAFT.exists() and INI.read_bytes()==before,'Stage changed active configuration')
                accept[0]=False
                count=history_count()
                click('Review / activate draft')
                # Wait for asynchronous review confirmation before accepting later dialogs.
                deadline=time.monotonic()+30
                while not (dialogs and 'Activate this saved draft?' in dialogs[-1]):
                    require(time.monotonic()<deadline,'Review dialog missing')
                    page.wait_for_timeout(100)
                # Wait until the async handler releases its busy flag before retrying.
                page.wait_for_timeout(250)
                require(not QUEUE.exists() and history_count()==count and INI.read_bytes()==before,'Cancelled review changed state')
                accept[0]=True
                click('Review / activate draft')
                deadline=time.monotonic()+120
                while not (not DRAFT.exists() and not QUEUE.exists() and not JOURNAL.exists() and INI.read_bytes()!=before):
                    require(time.monotonic()<deadline,'Browser activation did not finish')
                    page.wait_for_timeout(250)
                wait_for(lambda: not DRAFT.exists() and not QUEUE.exists() and not JOURNAL.exists() and INI.read_bytes()!=before,'Browser activation did not finish')
                require(json.loads(HISTORY.read_text())[-1]['result']=='ACTIVATED','Activation history mismatch')
                page.wait_for_function('window.URF && URF.state.connected',timeout=60000)
                # A restart invalidates the prior token; explicitly reauthenticate.
                page.reload(wait_until='domcontentloaded')
                page.wait_for_function('window.URF && URF.state.connected')
                expect(login).to_be_visible(timeout=30000)
                sign_in(cfg['Admin']['Password'])
                expect(content).to_be_visible()
                modules=refresh()
                expect(modules.get_by_role('checkbox',name='Enable module Z',exact=True)).to_be_checked(checked=add)
                click('Activation status')
                expect(page.locator('#general-activation-note')).to_contain_text('ACTIVATED')
            change(True)
            print('[PASS] Browser checkbox, validate, stage, cancel, confirm, restart, login and history',flush=True)
            change(False)
            require(INI.read_bytes()==original,'Browser removal did not restore original configuration')
            print('[PASS] Browser removal restored byte-identical INI',flush=True)
            context.close()
            browser.close()
    finally:
        # On failure leave pending transactions intact for diagnosis; runner is disposable.
        if MARKER.exists() and not QUEUE.exists() and not JOURNAL.exists():
            control('disable')
    require(not MARKER.exists() and not DRAFT.exists(),'Unexpected remaining authorization or draft')
    wait_for(lambda: json.loads((STATE/'health.json').read_text()).get('healthy') is True and
             json.loads((STATE/'health.json').read_text()).get('activation_enabled') is False,'Disarmed supervisor unhealthy')

if __name__=='__main__': main()
