"""Chromium coverage for XLX peer CRUD with synthetic Admin responses."""
from playwright.sync_api import expect, sync_playwright

from urf_peer_browser import load_admin


def run(page):
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    load_admin(page, protocol='xlx')
    page.evaluate('''fixture.list = {status: 'ok', enabled: false, modules: 'A', port: 0, peers: []}; fixture.mount()''')
    page.get_by_role('link', name='XLX Peer Links', exact=True).click()
    section = page.locator('#sec-xlx-peers')
    refresh = section.get_by_role('button', name='Refresh')
    save = section.get_by_role('button', name='Save peer link')
    expect(section.get_by_text('XLXPeer is disabled', exact=False)).to_be_visible()
    expect(save).to_be_disabled()
    page.evaluate('Object.assign(fixture.list, {enabled: true, port: 20002})')
    refresh.click()
    expect(section.get_by_text('No XLX peer links saved')).to_be_visible()
    expect(section.get_by_label('UDP port')).to_have_value('20002')
    section.get_by_label('Peer callsign').fill('xlx222')
    section.get_by_label('Peer host').fill('peer.invalid')
    section.get_by_role('checkbox', name='Module A').check()

    def confirm(button, command, data):
        page.once('dialog', lambda dialog: dialog.accept())
        button.click()
        assert page.evaluate('fixture.commands.at(-1)') == {'cmd': 'xlx_peer_' + command, 'data': data}

    data = dict(callsign='XLX222', address='peer.invalid', modules='A', port=20002)
    confirm(save, 'add', data)
    page.evaluate('p => fixture.finishWrite({status: "ok"}, p)',
                  data | {'port': 10002, 'saved_port': '10002', 'effective_port': 20002, 'connected': False, 'revision': 'a' * 64})
    row = section.get_by_role('row').filter(has_text='XLX222')
    expect(row).to_contain_text('No live session')
    expect(section.get_by_role('columnheader', name='Saved UDP port')).to_be_visible()
    expect(section.get_by_role('columnheader', name='Effective UDP port')).to_be_visible()
    expect(row.get_by_role('cell', name='10002', exact=True)).to_be_visible()
    expect(row.get_by_role('cell', name='20002', exact=True)).to_be_visible()
    row.get_by_role('button', name='Edit').click()
    expect(section.get_by_label('UDP port')).to_have_value('20002')
    expect(section.get_by_label('Peer callsign')).not_to_be_editable()
    section.get_by_label('Peer host').fill('changed.invalid')
    data['address'] = 'changed.invalid'
    save_edit = section.get_by_role('button', name='Save peer changes')
    confirm(save_edit, 'edit', data | {'revision': 'a' * 64})
    page.evaluate('fixture.finishWrite({status: "error", message: "stale peer selection"})')
    expect(section.locator('#xlx-peer-alerts')).to_contain_text('stale peer selection')
    section.get_by_role('button', name='Cancel edit').click()
    row.get_by_role('button', name='Edit').click()
    section.get_by_label('Peer host').fill(data['address'])
    confirm(save_edit, 'edit', data | {'revision': 'a' * 64})
    page.evaluate('p => { fixture.list.peers = []; fixture.finishWrite({status: "ok"}, p); }',
                  data | {'saved_port': '20002', 'effective_port': 20002, 'connected': True, 'revision': 'b' * 64})
    expect(row).to_contain_text('changed.invalid')
    expect(row).to_contain_text('Connected (callsign match)')
    page.evaluate('''() => {
        Object.assign(fixture.list, {port: 49001, write_blocked: 'XLXPeer listener port 49001 is outside 1024–49000. Add and edit are unavailable.'});
        fixture.list.peers[0].effective_port = 49001;
        fixture.list.peers.push({callsign: 'XLX-01', address: '<b>legacy.invalid</b>', modules: 'AA', port: null,
            saved_port: '10002<em>', effective_port: 49001, connected: false});
    }''')
    refresh.click()
    expect(section.get_by_text('Add and edit are unavailable.', exact=False)).to_be_visible()
    expect(save).to_be_disabled()
    expect(row.get_by_role('button', name='Edit')).to_be_disabled()
    legacy = section.get_by_role('row').filter(has_text='XLX-01')
    expect(legacy.get_by_role('cell', name='10002<em>', exact=True)).to_be_visible()
    expect(legacy.get_by_role('cell', name='<b>legacy.invalid</b>', exact=True)).to_be_visible()
    expect(legacy.locator('b, em, button')).to_have_count(0)
    confirm(row.get_by_role('button', name='Delete'), 'delete',
            {'callsign': 'XLX222', 'revision': 'b' * 64, 'confirmed': True})
    page.evaluate('fixture.list.peers = []; fixture.finishWrite({status: "ok"})')
    expect(section.get_by_text('No XLX peer links saved')).to_be_visible()
    expect(section.locator('#xlx-peer-alerts')).to_contain_text('does not confirm a disconnect')
    assert not errors, errors
    print('[PASS] XLX browser capability, add, edit, stale rejection, delete and readback')


if __name__ == '__main__':
    with sync_playwright() as playwright:
        with playwright.chromium.launch() as browser:
            run(browser.new_page())
