"""Exercise the real Admin software update controls in offline Chromium."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://dashboard.invalid/'
CANDIDATE = 'abcd1234567890fedcba' * 2
APPROVAL = 'e' * 40
OTHER_APPROVAL = APPROVAL[:-1] + 'f'
INSTALLED = '1' * 40
CHECKED_AT = 1_800_000_000


def load_admin(page, reload=False):
    if reload:
        page.reload()
    else:
        page.route('**/*', lambda route: route.fulfill(
            status=200, content_type='text/html', body='<main id="fixture"></main>'
        ) if route.request.url == ORIGIN else route.abort())
        page.goto(ORIGIN)
        page.clock.install(time=CHECKED_AT * 1000)
        page.clock.pause_at(CHECKED_AT * 1000 + 60_000)
    page.add_style_tag(path=ROOT / 'source/dashboard/css/dashboard.css')
    page.evaluate('''() => {
        const f = window.fixture = {
            reads: [], writes: [], commands: [], restart: false,
            disconnect() { URF.state.connected = false; URF.onClose.forEach(fn => fn()); },
            reconnect() { URF.state.connected = true; URF.onOpen.forEach(fn => fn()); },
            mount() {
                const old = document.getElementById('fixture'), fresh = old.cloneNode(false);
                old.replaceWith(fresh);
                URF.pages.admin.mount(fresh);
            },
            remount() { URF.pages.admin.unmount(); f.mount(); }
        };
        window.URF = {
            h: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;')
                .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;'),
            state: {connected: true}, pages: {}, onOpen: [], onClose: [],
            request(cmd, data) {
                f.commands.push(cmd);
                if (cmd === 'auth') return Promise.resolve(f.restart && data.token
                    ? {status: 'error', code: 'auth'} : {status: 'ok', token: 'synthetic-session'});
                if (cmd === 'software_update_status') return new Promise(resolve => f.reads.push(resolve));
                if (cmd === 'software_update_request') return new Promise(resolve => f.writes.push({data, resolve}));
                return Promise.resolve({status: 'ok'});
            }
        };
    }''')
    page.add_script_tag(path=ROOT / 'source/dashboard/js/admin.js')
    page.evaluate('fixture.mount()')


def status(availability='ready', mode='manual', phase='available', installed=INSTALLED, candidate=CANDIDATE,
           checked_at=CHECKED_AT, approval=None):
    return dict(status='ok', availability=availability, format=1, mode=mode, phase=phase,
                installed=installed, candidate=candidate, checked_at=checked_at,
                approval=(APPROVAL if candidate else '') if approval is None else approval)


def respond(page, index, response):
    page.wait_for_function('(index) => fixture.reads.length > index', arg=index)
    page.evaluate('([index, reply]) => fixture.reads[index](reply)', [index, response])


def sign_in(page):
    form = page.locator('#login-form')
    form.get_by_label('User', exact=True).fill('synthetic-user')
    form.get_by_label('Password', exact=True).fill('synthetic-password')
    form.get_by_role('button', name='Sign in').click()


def check_applying_lifetime(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    refresh = maintenance.get_by_role('button', name='Refresh update status', exact=True)
    respond(page, 0, status('busy', phase='applying', checked_at=CHECKED_AT - 901))
    expect(maintenance).to_contain_text('Host is updating')
    expect(update).to_be_disabled()
    refresh.click()
    respond(page, 1, status('read_only', phase='interrupted', checked_at=CHECKED_AT - 901))
    expect(maintenance).to_contain_text('update was interrupted')
    expect(maintenance).to_contain_text('reconcil')
    expect(maintenance).to_contain_text(CANDIDATE[:12])
    expect(update).to_be_disabled()
    assert page.evaluate('fixture.writes.length') == 0
    print('[PASS] Old applying and interrupted reports remain distinct; no replay', flush=True)
    page.close()


def check_approval_identity(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    refresh = maintenance.get_by_role('button', name='Refresh update status', exact=True)
    missing = status()
    del missing['approval']
    for index, invalid in enumerate((missing, status(approval=''), status(approval='E' * 40))):
        if index:
            refresh.click()
        respond(page, index, invalid)
        expect(maintenance).to_contain_text('Software updates are unavailable')
        expect(update).to_be_disabled()

    refresh.click()
    respond(page, 3, dict(status(), tag='urf-update-007'))
    expect(maintenance.locator('#software-update-status')).to_have_text('Approved update available: urf-update-007')
    expect(maintenance.locator('#software-update-details')).to_contain_text(CANDIDATE[:12])
    dialogues = []

    def confirm(dialog):
        dialogues.append(dialog.message)
        dialog.accept()

    page.on('dialog', confirm)
    update.click()
    assert page.evaluate('fixture.writes[0].data') == dict(candidate=CANDIDATE, approval=APPROVAL, confirmation='UPDATE')
    assert 'urf-update-007' in dialogues[0] and CANDIDATE in dialogues[0] and APPROVAL in dialogues[0]
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    expect(maintenance.locator('#software-update-status')).to_have_text('Waiting to update')
    respond(page, 4, status())  # Same offer snapshot that preceded the acknowledgement.
    expect(maintenance.locator('#software-update-status')).to_have_text('Waiting to update')
    expect(update).to_be_disabled()
    expect(update).to_have_css('cursor', 'not-allowed')
    expect(maintenance.get_by_role('button', name='Dismiss update tracking')).to_be_disabled()
    update.evaluate('(button) => { button.click(); URFAdmin.requestSoftwareUpdate(); }')
    assert len(dialogues) == 1 and page.evaluate('fixture.writes.length') == 1
    refresh.click()
    # A strict full-SHA mismatch, even if the displayed prefix is identical.
    respond(page, 5, status('busy', approval=OTHER_APPROVAL))
    expect(maintenance).not_to_contain_text('Waiting to update')
    expect(update).to_be_disabled()
    refresh.click()
    respond(page, 6, status(approval=OTHER_APPROVAL))
    expect(maintenance.locator('#software-update-status')).to_have_text('Approved update available.')
    expect(update).to_be_enabled()
    assert page.evaluate('fixture.writes.length') == 1, 'A changed approval replayed a request'
    update.click()
    assert page.evaluate('fixture.writes[1].data.approval') == OTHER_APPROVAL and OTHER_APPROVAL in dialogues[1]
    print('[PASS] Missing/invalid approval is unusable; replaced approval for the same commit needs a new confirmation', flush=True)
    page.close()


def check_fresh_retry(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    page.on('dialog', lambda dialog: dialog.accept())
    respond(page, 0, dict(status(), tag='urf-update-7\n'))
    heading = maintenance.locator('#software-update-status')
    expect(heading).to_have_text('Approved update available.')
    update.click()
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    respond(page, 1, status('busy'))
    expect(heading).to_have_text('Waiting to update')
    refresh = maintenance.get_by_role('button', name='Refresh update status', exact=True)
    refresh.click()
    respond(page, 2, status(checked_at=CHECKED_AT + 901))
    expect(heading).to_have_text('Approved update available.')
    expect(update).to_be_enabled()
    assert page.evaluate('fixture.writes.length') == 1
    print('[PASS] New host check re-enables an exact same-offer retry; malformed tag ignored', flush=True)
    page.close()


def check_dismiss_unavailable(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    heading = maintenance.locator('#software-update-status')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    refresh = maintenance.get_by_role('button', name='Refresh update status')
    dismiss = maintenance.get_by_role('button', name='Dismiss update tracking')
    page.on('dialog', lambda dialog: dialog.accept())
    respond(page, 0, status())
    update.click()
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    respond(page, 1, status())
    expect(heading).to_have_text('Waiting to update')
    expect(dismiss).to_be_disabled()
    refresh.click()
    respond(page, 2, {'status': 'error', 'message': 'No answer'})
    expect(heading).to_contain_text('Current update progress is unavailable')
    expect(dismiss).to_be_enabled()
    expect(maintenance).to_contain_text('does not cancel the host request')
    dismiss.click()
    respond(page, 3, status())
    expect(heading).to_have_text('Waiting for a fresh host status report.')
    expect(dismiss).to_be_hidden()
    expect(update).to_be_disabled()
    assert page.evaluate('fixture.writes.length') == 1
    load_admin(page, reload=True)
    respond(page, 0, status())
    expect(heading).to_have_text('Waiting for a fresh host status report.')
    expect(dismiss).to_be_hidden()
    expect(update).to_be_disabled()
    refresh.click()
    respond(page, 1, status(checked_at=CHECKED_AT + 1))
    expect(update).to_be_enabled()
    assert page.evaluate('fixture.writes.length') == 0
    print('[PASS] Dismiss unavailable tracking without canceling or unlocking a stale offer, including after reload', flush=True)
    page.close()


def check_update(browser):
    check_applying_lifetime(browser)
    check_approval_identity(browser)
    check_fresh_retry(browser)
    check_dismiss_unavailable(browser)
    check_restart_progress(browser)
    check_target_reload(browser)
    page = browser.new_page()
    page.set_default_timeout(3000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    load_admin(page)
    assert page.evaluate('fixture.reads.length') == 0, 'Update status requested before login'
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    expect(maintenance.get_by_role('heading', name='Signed software update', exact=True)).to_be_visible()
    check = maintenance.get_by_role('button', name='Refresh update status', exact=True)
    update = maintenance.get_by_role('button', name='Update', exact=True)
    expect(update).to_be_disabled()
    respond(page, 0, dict(status='ok', availability='unavailable'))
    expect(maintenance).to_contain_text('Software updates are unavailable')
    expect(update).to_be_disabled()

    check.click()
    respond(page, 1, status('read_only', 'automatic'))
    expect(maintenance).to_contain_text('Automatic updates are managed by the host')
    expect(update).to_be_disabled()
    print('[PASS] Authenticated status, unavailable and automatic/read-only controls', flush=True)

    check.click()
    respond(page, 2, status())
    expect(maintenance).to_contain_text(CANDIDATE[:12])
    expect(maintenance).not_to_contain_text(CANDIDATE)
    expect(update).to_be_enabled()
    dialogues = []

    def confirm(dialog):
        dialogues.append(dialog.message)
        if len(dialogues) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on('dialog', confirm)
    update.click()
    assert page.evaluate('fixture.writes.length') == 0, 'Cancellation queued an update'
    update.click()
    expect(update).to_be_disabled()
    assert page.evaluate('fixture.writes.map(w => w.data)') == [
        dict(candidate=CANDIDATE, approval=APPROVAL, confirmation='UPDATE'),
    ]
    for warning in dialogues:
        assert CANDIDATE[:12] in warning and 'disconnect' in warning
        assert 'This update may take 10–15 minutes. Please be patient. The reflector will restart, and you’ll need to sign back in to Admin.' in warning
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    expect(maintenance).to_contain_text('Waiting to update')
    expect(maintenance).not_to_contain_text('Update installed')
    respond(page, 3, status('busy'))
    expect(update).to_be_disabled()
    check.click()
    respond(page, 4, status('read_only', phase='updated', installed=CANDIDATE, candidate=''))
    expect(maintenance).to_contain_text('Requested revision is installed')
    expect(maintenance).not_to_contain_text('Waiting to update')
    assert page.evaluate('fixture.writes.length') == 1
    print('[PASS] Warning, cancel, one exact-candidate confirmation, queued vs. installed', flush=True)

    check.click()
    page.wait_for_function('fixture.reads.length === 6')
    # A newer reply must win even if an older response incorrectly reports readiness.
    check.click()
    respond(page, 6, status('read_only', phase='idle', candidate=''))
    expect(maintenance).to_contain_text('No approved update is available')
    respond(page, 5, status())
    expect(update).to_be_disabled()
    expect(maintenance).not_to_contain_text('Approved revision:')

    check.click()
    page.wait_for_function('fixture.reads.length === 8')
    page.evaluate('fixture.remount()')
    respond(page, 8, status('read_only', phase='idle', candidate=''))
    respond(page, 7, dict(status='error', code='auth'))
    expect(maintenance).to_be_visible()
    expect(update).to_be_disabled()
    assert page.evaluate('sessionStorage.getItem("urf-admin-token")') == 'synthetic-session'
    assert page.evaluate('fixture.writes.length') == 1
    check.click()
    respond(page, 9, status(candidate='a' * 39 + '\n'))
    expect(maintenance).to_contain_text('Current update progress is unavailable')
    expect(update).to_be_disabled()

    check.click()
    respond(page, 10, status())
    update.click()
    assert page.evaluate('fixture.writes.length') == 2
    page.evaluate('fixture.remount()')
    expect(maintenance).to_be_visible()
    expect(update).to_be_disabled()
    page.evaluate('fixture.writes[1].resolve({status: "error", code: "auth"})')
    expect(check).to_be_enabled()
    expect(maintenance).to_be_visible()
    assert page.evaluate('sessionStorage.getItem("urf-admin-token")') == 'synthetic-session'
    assert page.evaluate('fixture.reads.length') == 11, 'An old write reply refreshed a new generation'
    check.click()
    respond(page, 11, status('busy'))
    expect(update).to_be_disabled()
    page.clock.fast_forward(10000)
    respond(page, 12, status('busy'))
    assert page.evaluate('fixture.writes.length') == 2
    assert not errors, errors
    print('[PASS] Invalid SHA and stale status/write replies cannot enable or sign out the current view; no replay', flush=True)
    page.close()


def check_restart_progress(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    respond(page, 0, status())
    page.on('dialog', lambda dialog: dialog.accept())
    update.click()
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    respond(page, 1, status('busy'))
    expect(maintenance).to_contain_text('Waiting to update')
    expect(maintenance).not_to_contain_text('Requested revision is not installed')
    page.clock.run_for(10000)
    respond(page, 2, {'status': 'error', 'message': 'No answer'})
    expect(maintenance).to_contain_text('Current update progress is unavailable')
    expect(maintenance).not_to_contain_text('Waiting to update')
    expect(update).to_be_disabled()
    page.clock.run_for(10000)
    respond(page, 3, status('busy', phase='applying'))
    expect(maintenance).to_contain_text('Host is updating')
    expect(maintenance).not_to_contain_text('Waiting to update')
    expect(maintenance).not_to_contain_text('Requested revision is not installed')
    expect(update).to_be_disabled()
    update.evaluate('(button) => { button.click(); URFAdmin.requestSoftwareUpdate(); }')
    assert page.evaluate('fixture.writes.length') == 1
    page.evaluate('fixture.disconnect(); fixture.reconnect()')
    respond(page, 4, status('busy', phase='applying'))
    expect(maintenance).to_contain_text('Host is updating')
    assert page.evaluate('sessionStorage.getItem("urf-admin-token")') == 'synthetic-session'
    page.evaluate('fixture.disconnect()')
    expect(maintenance).to_contain_text('Disconnected')
    expect(maintenance).not_to_contain_text('Update installed')
    page.clock.run_for(20000)
    assert page.evaluate('fixture.reads.length') == 5
    page.evaluate('fixture.restart = true; fixture.reconnect()')
    expect(page.locator('#admin-login')).to_contain_text('Sign in to check the update result')
    assert page.evaluate('sessionStorage.getItem("urf-admin-token")') is None
    assert page.evaluate('fixture.reads.length') == 5
    sign_in(page)
    respond(page, 5, status('read_only', phase='interrupted', candidate=''))
    expect(maintenance).to_contain_text('update was interrupted')
    page.clock.run_for(10000)
    installed = status('read_only', phase='idle', installed=CANDIDATE, candidate='')
    respond(page, 6, installed)
    expect(maintenance).to_contain_text('Requested revision is installed')
    page.clock.run_for(10000)
    respond(page, 7, installed)
    expect(maintenance).to_contain_text('Requested revision is installed')
    assert page.evaluate('fixture.writes.length') == 1
    print('[PASS] Automatic polling, unavailable status, restart sign-in and installed revision without replay', flush=True)
    page.close()


def check_target_reload(browser):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    respond(page, 0, status())
    page.on('dialog', lambda dialog: dialog.accept())
    maintenance.get_by_role('button', name='Update', exact=True).click()
    assert page.evaluate('fixture.writes.length') == 1
    assert page.evaluate('JSON.parse(sessionStorage.getItem("urf-admin-update-target"))') == dict(
        candidate=CANDIDATE, approval=APPROVAL, queued=False)
    page.evaluate('sessionStorage.removeItem("urf-admin-token")')
    load_admin(page, reload=True)
    expect(page.locator('#admin-login')).to_contain_text('Sign in to check the update result')
    sign_in(page)
    respond(page, 0, status('busy'))
    expect(maintenance).not_to_contain_text('Waiting to update')
    expect(maintenance).to_contain_text('Queueing was not confirmed')
    refresh = maintenance.get_by_role('button', name='Refresh update status')
    refresh.click()
    respond(page, 1, status('read_only', phase='interrupted'))
    expect(maintenance).to_contain_text('update was interrupted')
    refresh.click()
    respond(page, 2, status('read_only', phase='updated', candidate=''))
    expect(maintenance).to_contain_text('The completed update is not the one you requested')
    expect(maintenance).not_to_contain_text('Requested revision is installed')
    refresh.click()
    installed = status('read_only', phase='idle', installed=CANDIDATE, candidate='')
    respond(page, 3, installed)
    expect(maintenance).to_contain_text('Requested revision is installed')
    maintenance.get_by_role('button', name='Dismiss update tracking').click()
    assert page.evaluate('sessionStorage.getItem("urf-admin-update-target")') is None
    load_admin(page, reload=True)
    respond(page, 0, installed)
    expect(maintenance).not_to_contain_text('Requested revision is installed')
    assert page.evaluate('fixture.writes.length') == 0
    maintenance.get_by_role('button', name='Refresh update status').click()
    respond(page, 1, status())
    maintenance.get_by_role('button', name='Update', exact=True).click()
    page.get_by_role('button', name='Sign out').click()
    expect(page.locator('#admin-login')).to_be_visible()
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    assert page.evaluate('sessionStorage.getItem("urf-admin-update-target")') is None
    page.evaluate('''sessionStorage.setItem("urf-admin-update-target", JSON.stringify(
        {candidate: "invalid", approval: "a".repeat(40), queued: true}))''')
    load_admin(page, reload=True)
    expect(page.locator('#admin-login')).not_to_contain_text('Sign in to check the update result')
    assert page.evaluate('sessionStorage.getItem("urf-admin-update-target")') is None
    assert page.evaluate('fixture.writes.length') == 0
    print('[PASS] Unacknowledged write, reload, unrelated reports, dismissal, logout and invalid storage without replay', flush=True)
    page.close()


def check_rejected_replacement(browser, sign_out=False):
    page = browser.new_page()
    page.set_default_timeout(3000)
    load_admin(page)
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    update = maintenance.get_by_role('button', name='Update', exact=True)
    target = 'JSON.parse(sessionStorage.getItem("urf-admin-update-target"))'
    accepted = dict(candidate=CANDIDATE, approval=APPROVAL, queued=True)
    replacement = 'b' * 40
    page.on('dialog', lambda dialog: dialog.accept())
    respond(page, 0, status())
    update.click()
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    respond(page, 1, status(candidate=replacement, approval=OTHER_APPROVAL))
    assert page.evaluate(target) == accepted
    update.click()
    assert page.evaluate('fixture.writes[1].data') == dict(
        candidate=replacement, approval=OTHER_APPROVAL, confirmation='UPDATE')
    if sign_out:
        page.get_by_role('button', name='Sign out').click()
        expect(page.locator('#admin-login')).to_be_visible()
    page.evaluate('fixture.writes[1].resolve({status: "error", code: "update_busy"})')
    if sign_out:
        assert page.evaluate(target) is None, 'Late rejection restored tracking after sign-out'
        print('[PASS] Late replacement rejection does not undo sign-out', flush=True)
    else:
        installed = status('read_only', phase='idle', installed=CANDIDATE, candidate='')
        respond(page, 2, installed)
        assert page.evaluate(target) == accepted, 'Busy replacement discarded the accepted target'
        expect(maintenance).to_contain_text('Requested revision is installed')
        expect(maintenance.get_by_role('button', name='Dismiss update tracking')).to_be_visible()
        print('[PASS] Busy replacement preserves accepted target and its installed result', flush=True)
    page.close()


if __name__ == '__main__':
    with sync_playwright() as playwright, playwright.chromium.launch() as chromium:
        check_update(chromium)
        check_rejected_replacement(chromium)
        check_rejected_replacement(chromium, sign_out=True)
