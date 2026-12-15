"""Offline Chromium checks for URF Peer Links in the mounted Admin dashboard."""
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def load_admin(page, *, token: str | None = 'synthetic-session', hold_auth=False, protocol='urf'):
    page.route('**/*', lambda route: route.fulfill(
        status=200, content_type='text/html', body='<main id="fixture"></main>'
    ) if route.request.url == 'https://dashboard.invalid/' else route.abort())
    page.goto('https://dashboard.invalid/')
    page.add_style_tag(path=ROOT / 'source/dashboard/css/dashboard.css')
    page.evaluate('''({token, holdAuth, protocol}) => {
        if (token) sessionStorage.setItem('urf-admin-token', token);
        const fixture = window.fixture = {
            list: {status: 'error', message: 'unknown command: urf_peer_list'},
            commands: [],
            listReplies: null,
            authReplies: holdAuth ? [] : null,
            finishWrite(response, peer) {
                if (peer) fixture.list.peers.push(peer);
                fixture.writeReply(response);
                fixture.writeReply = null;
            },
            mount() {
                const old = document.getElementById('fixture'), fresh = old.cloneNode(false);
                old.replaceWith(fresh);
                URF.pages.admin.mount(fresh);
            },
            unmount() {
                URF.pages.admin.unmount();
                document.getElementById('fixture').replaceChildren();
            }
        };
        window.URF = {
            h: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;')
                .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;'),
            state: {connected: true}, pages: {}, onOpen: [], onClose: [],
            request(cmd, data) {
                fixture.commands.push({cmd, data});
                if (cmd === 'auth' && fixture.authReplies) {
                    return new Promise(resolve => fixture.authReplies.push(resolve));
                }
                if (cmd === protocol + '_peer_list') {
                    if (fixture.listReplies) return new Promise(resolve => fixture.listReplies.push(resolve));
                    return Promise.resolve(fixture.list);
                }
                if (['add', 'edit', 'delete'].some(action => cmd === protocol + '_peer_' + action))
                    return new Promise(resolve => { fixture.writeReply = resolve; });
                if (cmd === 'status') return Promise.resolve({status: 'ok', reflector: 'URF000', modules: 'ABZ'});
                return Promise.resolve({status: 'ok'});
            }
        };
    }''', {'token': token, 'holdAuth': hold_auth, 'protocol': protocol})
    page.add_script_tag(path=ROOT / 'source/dashboard/js/admin.js')


def check_stale_auth_reply(browser, *, resume):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(3000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        token = 'synthetic-session' if resume else None
        load_admin(page, token=token, hold_auth=True)
        page.evaluate('fixture.mount()')

        def sign_in():
            form = page.locator('#login-form')
            form.get_by_label('User', exact=True).fill('synthetic-user')
            form.get_by_label('Password', exact=True).fill('synthetic-password')
            form.get_by_role('button', name='Sign in').click()

        if not resume:
            sign_in()
        assert page.evaluate('fixture.authReplies.length') == 1
        page.evaluate('fixture.unmount()')
        if resume:
            # A new Admin mount is waiting for its own resume reply.
            page.evaluate('fixture.mount()')
        commands = page.evaluate('fixture.commands')
        page.evaluate('''async () => {
            fixture.authReplies[0]({status: 'ok', token: 'old-auth-reply'});
            // Let promise callbacks and unhandled rejections run before checking.
            await new Promise(resolve => setTimeout(resolve, 0));
        }''')
        assert not errors, errors
        assert page.evaluate('fixture.commands') == commands, 'Stale auth started Admin refreshes'
        assert page.evaluate('sessionStorage.getItem("urf-admin-token")') == token

        if not resume:
            page.evaluate('fixture.mount()')
            sign_in()
        assert page.evaluate('fixture.authReplies.length') == 2
        page.evaluate('fixture.authReplies[1]({status: "ok", token: "fresh-auth-reply"})')
        expect(page.locator('#status-reflector')).to_have_text('URF000')
        expect(page.locator('#admin-content')).to_be_visible()
        assert not errors, errors
        print(f'[PASS] Stale Admin {"resume" if resume else "sign-in"} reply ignored', flush=True)
    finally:
        context.close()


def list_peers(page, refresh, *, enabled=True, modules='AB', peers=()):
    page.evaluate('(data) => { fixture.list = data; }', {
        'status': 'ok', 'enabled': enabled, 'modules': modules, 'peers': list(peers),
    })
    refresh.click()


def writes(page):
    return page.evaluate('fixture.commands.filter(c => c.cmd === "urf_peer_add").map(c => c.data)')


def peer_commands(page):
    return page.evaluate('fixture.commands.filter(c => c.cmd.startsWith("urf_peer_")).map(c => c.cmd)')


def check_confirmed_create(page, section, refresh, save):
    dialogues = []

    def confirm(dialog):
        dialogues.append(dialog.message)
        if len(dialogues) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on('dialog', confirm)
    list_peers(page, refresh)
    callsign = section.get_by_label('Peer callsign')
    host = section.get_by_label('Peer host')
    port = section.get_by_label('UDP port')
    alerts = section.locator('#urf-peer-alerts')
    expect(port).to_have_value('10017')

    save.click()
    callsign.fill('URFA01')
    save.click()
    host.fill('remote.invalid')
    save.click()
    expect(alerts).to_contain_text('Select at least one module')
    assert not dialogues and not writes(page)

    section.get_by_role('checkbox', name='Module B').check()
    section.get_by_role('checkbox', name='Module A').check()
    callsign.fill('DCS123')
    save.click()
    expect(alerts).to_contain_text('Enter a reflector callsign')
    assert not dialogues and not writes(page)
    callsign.fill('urfa01')
    host.fill('https://remote.invalid')
    save.click()
    expect(alerts).to_contain_text('host name or IP address')
    assert not dialogues and not writes(page)

    host.fill('remote.invalid')
    port.fill('10017.5')
    save.click()
    assert not dialogues and not writes(page)
    port.fill('')  # blank means the default, not zero and not a string
    refresh.click()
    expect(callsign).to_have_value('urfa01')
    expect(host).to_have_value('remote.invalid')
    expect(port).to_have_value('')
    expect(section.get_by_role('checkbox', name='Module A')).to_be_checked()
    expect(section.get_by_role('checkbox', name='Module B')).to_be_checked()

    save.click()  # cancel
    assert len(dialogues) == 1 and not writes(page)
    for part in ('URFA01', 'remote.invalid', '10017', 'AB'):
        assert part in dialogues[0], dialogues

    save.click()  # confirm
    payload = {'callsign': 'URFA01', 'address': 'remote.invalid', 'port': 10017, 'modules': 'AB'}
    assert writes(page) == [payload]
    assert type(writes(page)[0]['port']) is int
    expect(save).to_be_disabled()
    assert section.get_by_role('row').filter(has_text='URFA01').count() == 0
    page.evaluate('''(peer) => fixture.finishWrite({status: 'ok'}, {...peer, connected: false})''', payload)
    expect(alerts, 'An acknowledged write is saved, not necessarily connected').to_contain_text(
        'Saved peer link for URFA01. Check below for a live session for this callsign.'
    )
    row = section.get_by_role('row').filter(has_text='URFA01')
    expect(row.get_by_role('cell', name='No live session', exact=True)).to_be_visible()
    expect(callsign).to_have_value('')
    expect(host).to_have_value('')
    expect(section.get_by_role('checkbox', name='Module A')).not_to_be_checked()

    list_peers(page, refresh, peers=[dict(payload, connected=True)])
    expect(row.get_by_role('cell', name='Connected (callsign match)', exact=True)).to_be_visible()
    assert writes(page) == [payload]
    page.remove_listener('dialog', confirm)


def check_refresh_and_pending_write(page, section, refresh, save):
    list_peers(page, refresh)
    callsign = section.get_by_label('Peer callsign')
    host = section.get_by_label('Peer host')
    port = section.get_by_label('UDP port')
    alerts = section.locator('#urf-peer-alerts')
    callsign.fill('URFB02')
    host.fill('2001:db8::2')
    port.fill('14017')
    section.get_by_role('checkbox', name='Module A').check()
    section.get_by_role('checkbox', name='Module B').check()

    # Auto-refresh updates server state without resetting the operator's inputs.
    before = peer_commands(page)
    page.clock.fast_forward(10_000)
    assert peer_commands(page) == before + ['urf_peer_list']
    expect(callsign).to_have_value('URFB02')
    expect(host).to_have_value('2001:db8::2')
    expect(port).to_have_value('14017')
    expect(section.get_by_role('checkbox', name='Module B')).to_be_checked()

    # A superseded reply (even an auth error) cannot replace a newer list.
    page.evaluate('fixture.listReplies = []')
    refresh.click()
    list_peers(page, refresh, modules='A')
    page.evaluate('''() => {
        fixture.listReplies[1](fixture.list);
        fixture.listReplies[0]({status: 'error', code: 'auth'});
        fixture.listReplies = null;
    }''')
    removed = section.get_by_role('checkbox', name='Module B (no longer allowed)', exact=True)
    expect(removed).to_be_checked()
    expect(section.get_by_role('checkbox', name='Module A')).to_be_checked()
    before = writes(page)
    save.click()
    expect(alerts).to_contain_text('Uncheck any modules that no longer allow URF')
    assert writes(page) == before
    removed.uncheck()
    expect(removed).to_be_disabled()

    page.on('dialog', lambda dialog: dialog.accept())
    payload = {'callsign': 'URFB02', 'address': '2001:db8::2', 'port': 14017, 'modules': 'A'}
    save.click()
    assert writes(page) == before + [payload]
    expect(save).to_be_disabled()
    pending = peer_commands(page)
    # Simulate an extra submit reaching the handler despite disabled controls.
    section.locator('form').dispatch_event('submit', {'bubbles': True, 'cancelable': True})
    refresh.click()
    page.clock.fast_forward(10_000)
    assert peer_commands(page) == pending

    inert_markup = '<em data-peer-probe>No answer yet</em>'
    page.evaluate('(message) => fixture.finishWrite({status: "error", message})', inert_markup)
    expect(alerts).to_contain_text(inert_markup)
    expect(alerts).to_contain_text('Check the saved list before trying again')
    expect(section.locator('[data-peer-probe]')).to_have_count(0)
    expect(callsign).to_have_value('URFB02')
    expect(host).to_have_value('2001:db8::2')
    expect(port).to_have_value('14017')
    expect(section.get_by_role('checkbox', name='Module A')).to_be_checked()
    assert peer_commands(page) == pending + ['urf_peer_list']

    # Leaving Admin before the write settles must not start a detached refresh.
    save.click()
    page.evaluate('fixture.unmount()')
    pending = peer_commands(page)
    page.evaluate('(peer) => fixture.finishWrite({status: "ok"}, {...peer, connected: false})', payload)
    assert peer_commands(page) == pending
    page.evaluate('fixture.mount()')
    row = section.get_by_role('row').filter(has_text='URFB02')
    expect(row.get_by_role('cell', name='No live session', exact=True)).to_be_visible()
    expect(callsign).to_have_value('')
    expect(alerts).to_be_empty()
    assert writes(page) == before + [payload, payload]  # both individually confirmed


def check_existing_row(page, section, refresh):
    peer = dict(callsign='URFB02', address='remote.invalid', modules='AB',
                port=14017, connected=True, revision='a' * 64)
    list_peers(page, refresh, peers=[peer])
    row = section.get_by_role('row').filter(has_text='URFB02')
    row.get_by_role('button', name='Edit').click()
    list_peers(page, refresh, peers=[peer | {'revision': 'c' * 64}])
    page.once('dialog', lambda dialog: dialog.accept())
    section.get_by_role('button', name='Save peer changes').click()
    assert page.evaluate('fixture.commands.at(-1).data.revision') == 'a' * 64
    page.evaluate('fixture.finishWrite({status: "error", message: "stale peer selection; refresh the saved list"})')
    expect(section.locator('#urf-peer-alerts')).to_contain_text('stale peer selection')
    section.get_by_role('button', name='Cancel edit').click()
    expect(section.get_by_label('Peer callsign')).to_be_editable()
    list_peers(page, refresh, peers=[peer])
    row.get_by_role('button', name='Edit').click()
    expect(section.get_by_label('Peer callsign')).to_have_value('URFB02')
    expect(section.get_by_label('Peer callsign')).to_have_attribute('readonly', '')
    expect(section.get_by_label('UDP port')).to_have_value('14017')
    expect(section.get_by_role('checkbox', name='Module B')).to_be_checked()
    section.get_by_label('Peer host').fill('new.invalid')
    section.get_by_label('UDP port').fill('14018')
    section.get_by_role('checkbox', name='Module B').uncheck()
    page.once('dialog', lambda dialog: dialog.accept())
    section.get_by_role('button', name='Save peer changes').click()
    assert page.evaluate('fixture.commands.at(-1)') == {'cmd': 'urf_peer_edit', 'data': {
        'callsign': 'URFB02', 'address': 'new.invalid', 'modules': 'A', 'port': 14018, 'revision': 'a' * 64}}
    peer.update(address='new.invalid', modules='A', port=14018, revision='b' * 64)
    page.evaluate('peer => { fixture.list.peers = [peer]; fixture.finishWrite({status: "ok"}); }', peer)
    expect(row).to_contain_text('new.invalid')
    expect(row).to_contain_text('Connected (callsign match)')
    prior = peer_commands(page)
    page.once('dialog', lambda dialog: dialog.dismiss())
    row.get_by_role('button', name='Delete').click()
    assert peer_commands(page) == prior
    page.once('dialog', lambda dialog: dialog.accept())
    row.get_by_role('button', name='Delete').click()
    assert page.evaluate('fixture.commands.at(-1)') == {'cmd': 'urf_peer_delete', 'data': {
        'callsign': 'URFB02', 'revision': 'b' * 64, 'confirmed': True}}
    page.evaluate('fixture.list.peers = []; fixture.finishWrite({status: "ok"})')
    expect(section.get_by_text('No URF peer links saved')).to_be_visible()
    expect(section.locator('#urf-peer-alerts')).to_contain_text('does not confirm a disconnect')


def check_urf_peer_editor(browser):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(3000)
        # Pause before mount so even a slow runner cannot poll between assertions.
        page.clock.install(time=datetime(2026, 1, 1, tzinfo=timezone.utc))
        page.clock.pause_at(datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc))
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        load_admin(page)
        page.evaluate('fixture.mount()')
        expect(page.locator('#status-reflector')).to_have_text('URF000')
        nav = page.get_by_role('navigation', name='Admin sections')
        nav.get_by_role('link', name='URF Peer Links', exact=True).click()
        section = page.locator('#sec-urf-peers')
        expect(section.get_by_role('heading', name='URF Peer Links')).to_be_visible()
        refresh = section.get_by_role('button', name='Refresh', exact=True)
        save = section.get_by_role('button', name='Save peer link')
        expect(section.get_by_text('URF peer links are unavailable')).to_be_visible()
        expect(save).to_be_disabled()
        expect(nav.get_by_role('link', name='Talkgroups')).to_be_visible()

        page.evaluate('fixture.list = {status: "ok"}')
        refresh.click()
        expect(section.get_by_text('URF peer links are unavailable')).to_be_visible()
        expect(save).to_be_disabled()
        list_peers(page, refresh, enabled=False)
        expect(section.get_by_text('URF is disabled', exact=False)).to_be_visible()
        expect(save).to_be_disabled()
        list_peers(page, refresh, modules='')
        expect(section.get_by_text('No local modules permit URF', exact=False)).to_be_visible()
        expect(save).to_be_disabled()
        list_peers(page, refresh)
        expect(section.get_by_text('No URF peer links saved')).to_be_visible()
        expect(section.get_by_text('reciprocal', exact=False)).to_contain_text('same modules')
        expect(section.get_by_text('reciprocal', exact=False)).to_contain_text('URF enabled')
        expect(section.get_by_role('checkbox', name='Module A')).not_to_be_checked()
        expect(section.get_by_role('checkbox', name='Module B')).not_to_be_checked()
        expect(section.get_by_role('checkbox', name='Module Z')).to_have_count(0)
        expect(section.get_by_role('columnheader', name='Live session for callsign', exact=True)).to_be_visible()
        expect(section.get_by_role('table')).to_have_accessible_description(
            'Live sessions are matched by callsign only. '
            'An existing session may still use earlier settings instead of the saved host, UDP port or modules shown here.'
        )
        check_existing_row(page, section, refresh)

        inert_markup = '<em data-peer-probe>host</em>'
        list_peers(page, refresh, peers=[
            {'callsign': 'URFA01', 'address': inert_markup, 'modules': 'A',
             'port': 10017, 'connected': False},
            {'callsign': 'URFB02', 'address': 'remote.invalid', 'modules': 'AB',
             'port': 14017, 'connected': True},
        ])
        expect(section.get_by_role('row').filter(has_text='URFA01').get_by_role('cell')).to_have_text([
            'URFA01', inert_markup, 'A', '10017', 'No live session', '—',
        ])
        expect(section.get_by_role('row').filter(has_text='URFB02').get_by_role('cell')).to_have_text([
            'URFB02', 'remote.invalid', 'AB', '14017', 'Connected (callsign match)', '—',
        ])
        expect(section.locator('[data-peer-probe]')).to_have_count(0)
        check_confirmed_create(page, section, refresh, save)
        check_refresh_and_pending_write(page, section, refresh, save)
        assert not errors, errors
        print('[PASS] URF peer add, edit, stale rejection, delete confirmation, readback and navigation races', flush=True)
    finally:
        context.close()


if __name__ == '__main__':
    with sync_playwright() as playwright:
        with playwright.chromium.launch(headless=True) as browser:
            check_stale_auth_reply(browser, resume=False)
            check_stale_auth_reply(browser, resume=True)
            check_urf_peer_editor(browser)
