"""Offline browser regression for the DMR Network Manager's module picker."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check_mmdvm_module_picker(browser):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route('**/*', lambda route: route.abort())
        page.set_content('<main id="fixture"></main>')
        page.evaluate('''() => {
            const fixture = window.fixture = {
                protocols: 'M17,MMDVM', revision: 'initial', changes: [],
                clients: [{name: 'MMDVMClient', dmrid: 1234567, enabled: false}]
            };
            window.URF = {h: String, state: {}, pages: {}, onOpen: [], onClose: [],
                async request(command, data) {
                    const names = fixture.protocols.split(',');
                    const ok = {status: 'ok', revision: fixture.revision};
                    if (command === 'status') return ok;
                    if (command === 'bm_list') return {...ok, modules: 'AB',
                        compatible_modules: names.includes('MMDVMClient') ? 'A' : '',
                        clients: fixture.clients};
                    if (command === 'general_config_list') return {...ok,
                        groups: [{section: 'Modules', settings: [
                            {key: 'ProtocolsA', value: fixture.protocols, policy: 'live'},
                            {key: 'ProtocolsB', value: 'M17', policy: 'live'}
                        ]}], running_module_protocols: {A: names}};
                    if (command === 'general_config_edit') {
                        fixture.changes.push(data);
                        fixture.protocols = data.changes[0].value;
                        return {status: 'ok', revision: fixture.revision = 'updated'};
                    }
                    return {status: 'ok'};
                }
            };
        }''')
        page.add_script_tag(path=ROOT / 'source/dashboard/js/admin.js')
        page.evaluate('''() => {
            URF.pages.admin.mount(document.getElementById('fixture'));
            document.getElementById('admin-content').style.display = '';
            document.getElementById('admin-login').style.display = 'none';
        }''')
        page.on('dialog', lambda dialog: dialog.accept())
        manager = page.locator('#sec-bm')
        config = page.locator('#sec-general-config')
        select = manager.locator('#bm-edit-module')
        network = manager.locator('#bm-edit-network')
        save = manager.get_by_role('button', name='Save & Apply', exact=True)
        notice = page.locator('#bm-module-note')

        def open_editor():
            manager.get_by_role('button', name='Refresh bridges').click()
            manager.get_by_role('button', name='Add client').click()
            expect(select).to_be_visible()

        open_editor()
        expect(notice).to_contain_text('No modules permit outbound MMDVMClient')
        expect(select).to_be_disabled()
        expect(save).to_be_disabled()
        manager.get_by_role('button', name='Cancel', exact=True).click()

        config.get_by_role('button', name='Refresh saved settings').click()
        config.locator('summary').filter(has_text='Modules').click()
        module_a = config.locator('[data-module="A"]')
        outbound = module_a.get_by_role('checkbox', name='MMDVMClient', exact=True)
        expect(outbound).not_to_be_checked()
        module_a.get_by_role('button', name='Select all').click()
        expect(outbound).not_to_be_checked()
        outbound.check()
        config.get_by_role('button', name='Save changes', exact=True).click()
        expect(page.locator('#general-config-note')).to_have_text('Saved; requested running settings verified.')
        assert page.evaluate('fixture.changes') == [{
            'action': 'apply', 'revision': 'initial', 'changes': [
                {'section': 'Modules', 'key': 'ProtocolsA', 'value': 'M17,MMDVM,MMDVMClient'}
            ]
        }]

        config.get_by_role('button', name='Refresh saved settings').click()
        config.locator('summary').filter(has_text='Modules').click()
        expect(outbound).to_be_checked()
        module_b = config.locator('[data-module="B"]')
        outbound_b = module_b.get_by_role('checkbox', name='MMDVMClient', exact=True)
        incoming_b = module_b.get_by_role('checkbox', name='MMDVM', exact=True)
        select_all_b = module_b.get_by_role('button', name='Select all')
        reset_b = module_b.get_by_role('button', name='Reset selection')
        expect(outbound_b).not_to_be_checked()
        expect(incoming_b).not_to_be_checked()
        select_all_b.click()
        expect(incoming_b).to_be_checked()
        expect(outbound_b, 'Bulk select on B must not copy the outbound grant on A').not_to_be_checked()

        reset_b.click()
        outbound_b.check()
        select_all_b.click()
        expect(incoming_b).to_be_checked()
        expect(outbound_b, 'Bulk select must retain a manual outbound opt-in on B').to_be_checked()
        reset_b.click()

        open_editor()
        expect(select.locator('option')).to_have_text(['Module A'])
        expect(save).to_be_enabled()
        expect(notice).to_be_empty()
        network.select_option('amcomm.network')
        expect(select).to_have_value('A')
        manager.get_by_role('button', name='Cancel', exact=True).click()

        page.evaluate('''() => fixture.clients.push({name: 'MMDVMClient.01', enabled: true,
            dmrid: 123456701, network: 'amcomm.network', talkgroups: [{tg: 123, mapping: 'A,TS2'}]})''')
        open_editor()
        expect(notice).to_contain_text('mapped to the other DMR network')
        expect(save).to_be_disabled()
        network.select_option('amcomm.network')
        expect(select).to_have_value('A')
        expect(save).to_be_enabled()
        expect(notice).to_be_empty()
        print('[PASS] MMDVM module permission, network filtering and empty-state recovery', flush=True)
    finally:
        context.close()


if __name__ == '__main__':
    with sync_playwright() as playwright:
        with playwright.chromium.launch(headless=True) as browser:
            check_mmdvm_module_picker(browser)
