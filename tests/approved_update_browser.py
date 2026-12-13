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


def load_admin(page):
    page.route('**/*', lambda route: route.fulfill(
        status=200, content_type='text/html', body='<main id="fixture"></main>'
    ) if route.request.url == ORIGIN else route.abort())
    page.goto(ORIGIN)
    page.clock.install(time=CHECKED_AT * 1000)
    page.clock.pause_at(CHECKED_AT * 1000 + 60_000)
    page.add_style_tag(path=ROOT / 'source/dashboard/css/dashboard.css')
    page.evaluate('''() => {
        const f = window.fixture = {
            reads: [], writes: [], commands: [],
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
                if (cmd === 'auth') return Promise.resolve({status: 'ok', token: 'synthetic-session'});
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
    expect(maintenance).to_contain_text('The host is applying the update')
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
    respond(page, 3, status())
    dialogues = []

    def confirm(dialog):
        dialogues.append(dialog.message)
        dialog.accept()

    page.on('dialog', confirm)
    update.click()
    assert page.evaluate('fixture.writes[0].data') == dict(candidate=CANDIDATE, approval=APPROVAL, confirmation='UPDATE')
    assert CANDIDATE in dialogues[0] and APPROVAL in dialogues[0]
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    expect(maintenance).to_contain_text('Update request queued')
    respond(page, 4, status('busy'))
    expect(maintenance).to_contain_text('Update request queued')
    refresh.click()
    respond(page, 5, status('busy', approval=OTHER_APPROVAL))
    expect(maintenance).not_to_contain_text('Update request queued')
    expect(update).to_be_disabled()
    refresh.click()
    respond(page, 6, status(approval=OTHER_APPROVAL))
    expect(update).to_be_enabled()
    assert page.evaluate('fixture.writes.length') == 1, 'A changed approval replayed a request'
    update.click()
    assert page.evaluate('fixture.writes[1].data.approval') == OTHER_APPROVAL and OTHER_APPROVAL in dialogues[1]
    print('[PASS] Missing/invalid approval is unusable; replaced approval for the same commit needs a new confirmation', flush=True)
    page.close()


def check_update(browser):
    check_applying_lifetime(browser)
    check_approval_identity(browser)
    page = browser.new_page()
    page.set_default_timeout(3000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    load_admin(page)
    assert page.evaluate('fixture.reads.length') == 0, 'Update status requested before login'
    sign_in(page)
    maintenance = page.locator('#sec-maint')
    expect(maintenance.get_by_role('heading', name='Software update', exact=True)).to_be_visible()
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
        assert CANDIDATE[:12] in warning and 'restart' in warning and 'disconnect' in warning and 'reload' in warning
    page.evaluate('fixture.writes[0].resolve({status: "ok", queued: true})')
    expect(maintenance).to_contain_text('Update request queued')
    expect(maintenance).not_to_contain_text('Update installed')
    respond(page, 3, status('busy'))
    expect(update).to_be_disabled()
    check.click()
    respond(page, 4, status('read_only', phase='updated', installed=CANDIDATE, candidate=''))
    expect(maintenance).to_contain_text('Update installed')
    expect(maintenance).not_to_contain_text('Update request queued')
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
    expect(maintenance).not_to_contain_text(CANDIDATE[:12])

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
    expect(maintenance).to_contain_text('Software updates are unavailable')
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


if __name__ == '__main__':
    with sync_playwright() as playwright, playwright.chromium.launch() as chromium:
        check_update(chromium)
