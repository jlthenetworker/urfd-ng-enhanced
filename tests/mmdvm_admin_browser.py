"""Offline browser regressions for the DMR Network Manager."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def mount_editor(context, clients, compatible='AB', runtime=None):
    page = context.new_page()
    page.set_default_timeout(3000)
    page.route('**/*', lambda route: route.abort())
    page.route('http://dashboard.example.test/', lambda route: route.fulfill(
        content_type='text/html', body='<main id="fixture"></main>'))
    page.goto('http://dashboard.example.test/')
    page.evaluate('''({clients, compatible, runtime}) => {
        const fixture = window.fixture = {saves: [], commands: [], logout: null};
        window.URF = {state: {}, pages: {}, onOpen: [], onClose: [],
            h: s => String(s ?? '').replace(/[&<>"']/g, c =>
                ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c])),
            async request(command, data) {
                fixture.commands.push(command);
                const ok = {status: 'ok', revision: 'fixture-revision'};
                if (command === fixture.delay) {
                    await new Promise(resolve => { fixture.resume = resolve; });
                }
                if (command === 'status') return {...ok, mmdvm_clients: runtime};
                if (command === 'bm_list') return {...ok, modules: 'AB',
                    compatible_modules: compatible, clients, ...fixture.listState};
                if (command === 'bm_save') {
                    fixture.saves.push(data);
                    return fixture.saveResponse || ok;
                }
                if (command === 'logout') return new Promise(resolve => { fixture.logout = resolve; });
                return ok;
            }
        };
    }''', {'clients': clients, 'compatible': compatible, 'runtime': runtime or []})
    page.add_script_tag(path=ROOT / 'source/dashboard/js/admin.js')
    page.evaluate('''() => {
        URF.pages.admin.mount(document.getElementById('fixture'));
        document.getElementById('admin-content').style.display = '';
        document.getElementById('admin-login').style.display = 'none';
    }''')
    dialogs = []

    def accept(dialog):
        dialogs.append(dialog.message)
        dialog.accept()

    page.on('dialog', accept)
    manager = page.locator('#sec-bm')
    manager.get_by_role('button', name='Refresh bridges').click()
    return page, manager, dialogs


def client(name='MMDVMClient', **overrides):
    return dict({'name': name, 'dmrid': 1234567, 'enabled': True,
                 'network': 'amcomm.network', 'master': 'relay.example.test',
                 'talkgroups': [{'tg': 123, 'mapping': 'A,TS1'}]}, **overrides)


def edit_client(manager, name='MMDVMClient'):
    manager.get_by_role('row').filter(has=manager.page.get_by_role(
        'cell', name=name, exact=True)).get_by_role('button', name='Edit').click()


def check_existing_settings_round_trip(browser):
    with browser.new_context() as context:
        settings = {'MasterAddress': 'relay.example.test', 'MasterPort': '62031',
                    'Network': 'amcomm.network', 'LocalPort': '0', 'Callsign': 'N0TEST',
                    'Latitude': '0', 'Longitude': '-12.5', 'Location': 'Test City',
                    'Description': '<em data-fixture-markup>plain text</em>',
                    'URL': 'https://example.test/a?x=1&y=2', 'RxFreq': '430000000',
                    'TxFreq': '439000000', 'Software': 'Test Software', 'Firmware': 'V1',
                    'FallbackDmrId': '0', 'BlockProtocols': 'M17,YSF'}
        page, manager, _ = mount_editor(context, [
            client(settings=settings, talkgroups=[{'tg': 123, 'mapping': 'A,ts1'}]),
            client('MMDVMClient.01', dmrid=123456701),
        ])
        edit_client(manager)
        editor = manager.locator('#bm-edit-panel')
        expect(editor.get_by_label('Client name')).not_to_be_editable()
        expect(editor.locator('#bm-edit-ts')).to_have_value('1')
        for key, value in settings.items():
            expect(editor.get_by_label(key, exact=True)).to_have_value(value)
        expect(editor.locator('[data-fixture-markup]')).to_have_count(0)
        expect(manager.get_by_text('Use only approved networks and configurations.', exact=False)).to_be_visible()
        expect(manager.get_by_text('BrandMeister prohibits hotspot/MMDVM reflector bridging.', exact=False)).to_be_visible()
        expect(manager.get_by_text('OpenBridge', exact=False)).to_be_visible()

        editor.get_by_label('Description', exact=True).fill('')
        editor.get_by_label('MasterPort', exact=True).fill('62032')
        editor.get_by_role('button', name='Save & Apply', exact=True).click()
        expect(editor).to_be_hidden()
        assert page.evaluate('fixture.saves') == [{
            'name': 'MMDVMClient', 'dmrid': '1234567', 'tg': '123', 'module': 'A',
            'ts': 1, 'enabled': True, 'create': False, 'network': 'amcomm.network',
            'revision': 'fixture-revision', 'settings': {'Description': '', 'MasterPort': '62032'},
        }]
        edit_client(manager, 'MMDVMClient.01')
        expect(editor.get_by_label('MasterAddress', exact=True)).to_be_hidden()
        expect(editor.locator('#bm-edit-network')).to_be_disabled()
        editor.get_by_role('button', name='Save & Apply', exact=True).click()
        expect(editor).to_be_hidden()
        assert page.evaluate("'settings' in fixture.saves[1]") is False
        print('[PASS] Existing MMDVM settings round trip and safe rendering', flush=True)


def check_legacy_timeslot_spelling(browser):
    with browser.new_context() as context:
        for suffix in ('Ts1', ' TS1', 'TS1,other'):
            _, manager, _ = mount_editor(context, [
                client(talkgroups=[{'tg': 123, 'mapping': 'A,' + suffix}]),
            ])
            edit_client(manager)
            expect(manager.locator('#bm-edit-ts'), 'Match the runtime default for ' + repr(suffix)).to_have_value('2')
    print('[PASS] Existing legacy timeslot spellings match the runtime', flush=True)


def check_mmdvm_module_permissions(browser):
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
        expect(notice).to_contain_text('conflict with existing DMR network mappings')
        expect(save).to_be_disabled()
        network.select_option('amcomm.network')
        expect(select).to_have_value('A')
        expect(save).to_be_enabled()
        expect(notice).to_be_empty()
        print('[PASS] MMDVM module permission, network filtering and empty-state recovery', flush=True)
    finally:
        context.close()


def check_secret_inputs_are_write_only(browser):
    with browser.new_context() as context:
        page, manager, _ = mount_editor(context, [
            client(settings={}, password_set=True, api_key_set=True),
            client('MMDVMClient.01', dmrid=123456701, enabled=False,
                   settings={}, password_set=False, api_key_set=False),
        ])
        editor = manager.locator('#bm-edit-panel')
        password = editor.get_by_label('Password', exact=True)
        api_key = editor.get_by_label('BrandMeisterApiKey', exact=True)
        add_password = editor.locator('#bm-edit-password')
        cancel = editor.get_by_role('button', name='Cancel', exact=True)
        save = editor.get_by_role('button', name='Save & Apply', exact=True)
        secret_a, secret_b = 'synthetic-bridge-value', 'synthetic-api-value'

        edit_client(manager)
        for field in (password, api_key):
            expect(field).to_have_attribute('type', 'password')
            expect(field).to_have_attribute('autocomplete', 'new-password')
            expect(field).to_have_value('')
            expect(field).to_have_attribute('placeholder', 'Configured; leave blank to keep')
        password.fill(secret_a)
        api_key.fill(secret_b)
        assert all(s not in page.content() for s in (secret_a, secret_b))
        assert page.evaluate('''() => [localStorage.length, sessionStorage.length]''') == [0, 0]
        edit_client(manager, 'MMDVMClient.01')
        for field in (password, api_key):
            expect(field).to_have_value('')
            expect(field).to_have_attribute('placeholder', 'Not configured')

        password.fill(secret_a)
        api_key.fill(secret_b)
        cancel.click()
        expect(editor).to_be_hidden()
        expect(password).to_have_value('')
        expect(api_key).to_have_value('')

        edit_client(manager)
        password.fill(secret_a)
        api_key.fill(secret_b)
        manager.get_by_role('button', name='Add client').click()
        expect(password).to_be_hidden()
        expect(password).to_have_value('')
        expect(api_key).to_have_value('')
        editor.get_by_label('DMR Network').select_option('amcomm.network')
        add_password.fill(secret_a)
        edit_client(manager)
        expect(add_password).to_have_value('')

        page.evaluate("fixture.saveResponse = {status: 'error', message: 'Rejected by fixture'}")
        password.fill(secret_a)
        api_key.fill(secret_b)
        save.click()
        expect(page.get_by_text('Rejected by fixture', exact=True)).to_be_visible()
        expect(password).to_have_value('')
        expect(api_key).to_have_value('')
        assert page.evaluate('fixture.saves[0].settings') == {
            'Password': secret_a, 'BrandMeisterApiKey': secret_b,
        }
        save.click()
        assert page.evaluate('fixture.saves.length') == 2
        assert page.evaluate("'settings' in fixture.saves[1]") is False

        password.fill(secret_a)
        api_key.fill(secret_b)
        page.get_by_role('button', name='Sign out').click()
        expect(password).to_have_value('')
        expect(api_key).to_have_value('')
        expect(editor).to_be_hidden()
        page.evaluate("fixture.logout({status: 'ok'})")
        expect(page.locator('#admin-login')).to_be_visible()
        print('[PASS] Write-only MMDVM secrets clear on save, cancel, switch and logout', flush=True)


def check_incomplete_client_can_stay_disabled(browser):
    with browser.new_context() as context:
        page, manager, dialogs = mount_editor(context, [client(
            dmrid=0, enabled=False, settings={}, password_set=False, api_key_set=False,
            missing_settings=['MasterAddress', 'MasterPort', 'Callsign', 'Password'],
            talkgroups=[], master='', network='',
        )], compatible='A', runtime=[{'name': 'MMDVMClient', 'disabled': True}])
        manager.get_by_role('button', name='Enable', exact=True).click()
        assert 'MasterAddress' in dialogs[-1] and 'Password' in dialogs[-1]
        assert 'bm_enable' not in page.evaluate('fixture.commands')

        edit_client(manager)
        editor = manager.locator('#bm-edit-panel')
        address = editor.get_by_label('MasterAddress', exact=True)
        enabled = editor.get_by_role('checkbox', name='Enabled')
        module = editor.locator('#bm-edit-module')
        save = editor.get_by_role('button', name='Save & Apply', exact=True)
        expect(address).to_have_value('')
        expect(address).to_have_attribute('placeholder', 'Not configured')
        expect(editor.get_by_label('DMR hotspot ID')).to_have_value('')
        expect(editor.get_by_text('Missing or invalid required settings:', exact=False)).to_contain_text(
            'MasterAddress, MasterPort, Callsign, Password')
        expect(editor.get_by_text('A DMR ID, talkgroup and module are required even when disabled.')).to_be_visible()
        editor.get_by_label('DMR hotspot ID').fill('1234567')
        editor.locator('#bm-edit-tg').fill('123')
        enabled.check()
        expect(module.locator('option')).to_have_text(['Module A'])
        save.click()
        assert 'MasterAddress' in dialogs[-1] and 'Password' in dialogs[-1]
        assert page.evaluate('fixture.saves') == []

        enabled.uncheck()
        module.select_option('B')  # B exists but is not permitted for outbound traffic.
        address.fill('relay.example.test')
        page.evaluate("fixture.saveResponse = {status: 'error', message: 'Mocked server validation'}")
        save.click()
        expect(page.get_by_text('Mocked server validation', exact=True)).to_be_visible()
        disabled_save = page.evaluate('fixture.saves[0]')
        assert disabled_save['enabled'] is False and disabled_save['module'] == 'B'
        assert disabled_save['settings'] == {'MasterAddress': 'relay.example.test'}

        enabled.check()
        expect(module).to_have_value('')
        expect(save).to_be_disabled()
        module.select_option('A')
        editor.get_by_label('MasterPort', exact=True).fill('62031')
        editor.get_by_label('Callsign', exact=True).fill('N0TEST')
        editor.get_by_label('Password', exact=True).fill('synthetic-placeholder-password')
        page.evaluate('fixture.saveResponse = null')
        save.click()
        expect(editor).to_be_hidden()
        enabled_save = page.evaluate('fixture.saves[1]')
        assert enabled_save['enabled'] is True and enabled_save['module'] == 'A'
        assert enabled_save['settings'] == dict(disabled_save['settings'], MasterPort='62031',
                                                Callsign='N0TEST', Password='synthetic-placeholder-password')
        print('[PASS] Incomplete clients cannot enable but can save disabled', flush=True)


def check_endpoint_change_notes_and_write_only_password(browser):
    with browser.new_context() as context:
        page, manager, dialogs = mount_editor(context, [
            client(settings={'MasterAddress': 'relay.example.test'}, password_set=True),
        ])
        edit_client(manager)
        editor = manager.locator('#bm-edit-panel')
        editor.get_by_label('MasterAddress', exact=True).fill('new.example.test')
        note = editor.get_by_text('Changing the destination (master address or port) requires a new password if one is already set.',
                                  exact=False)
        expect(note).to_be_visible()
        expect(note).to_contain_text('Primary client edits cannot redirect a named client with a saved password')
        password = editor.get_by_label('Password', exact=True)
        expect(password).to_have_value('')
        page.evaluate("fixture.saveResponse = {status: 'error', message: 'Enter a new password for this destination'}")
        editor.get_by_role('button', name='Save & Apply', exact=True).click()
        expect(page.get_by_text('Enter a new password for this destination', exact=True)).to_be_visible()
        assert len(dialogs) == 1 and 'Save configuration' in dialogs[0]
        assert page.evaluate('fixture.saves[0].settings') == {'MasterAddress': 'new.example.test'}
        expect(password).to_have_value('')
        print('[PASS] Destination change guidance never echoes or reuses a configured password', flush=True)


def check_settings_drive_network_filter(browser):
    with browser.new_context() as context:
        synthetic_amcomm = client('MMDVMClient.01', dmrid=123456701, talkgroups=[{'tg': 456, 'mapping': 'A,TS2'}])
        synthetic_bm = client('MMDVMClient.02', dmrid=123456702, network='brandmeister.network',
                              talkgroups=[{'tg': 567, 'mapping': 'B,TS2'}, {'tg': 789, 'mapping': 'B,TS1'}])
        neutral_master = 'relay.example.test'
        page, manager, dialogs = mount_editor(context, [
            client(network='brandmeister.network', master=neutral_master, settings={
                'Network': 'amcomm.network', 'MasterAddress': neutral_master,
            }), synthetic_amcomm, synthetic_bm,
        ], compatible='AB')
        edit_client(manager, 'MMDVMClient.02')
        assert 'one static TG' in dialogs[-1]

        edit_client(manager)
        editor = manager.locator('#bm-edit-panel')
        network = editor.get_by_label('Network', exact=True)
        master = editor.get_by_label('MasterAddress', exact=True)
        module = editor.locator('#bm-edit-module')
        modules = editor.locator('#bm-edit-module option')
        save = editor.get_by_role('button', name='Save & Apply', exact=True)
        expect(modules).to_have_text(['Module A'])  # Explicit setting beats the address and list fallback.
        expect(editor.get_by_role('link', name='Browse AmComm talkgroups')).to_be_visible()
        network.fill('BrandMeister.Network')
        expect(module).to_have_value('')
        expect(modules).to_have_text(['Select an eligible module', 'Module B'])
        expect(save).to_be_disabled()
        assert page.evaluate('fixture.saves') == []
        module.select_option('B')
        expect(save).to_be_enabled()
        master.fill('3102.repeater.net')
        network.fill('')
        expect(modules).to_have_text(['Module B'])  # A known BrandMeister address can infer the network.
        network.fill('amcomm.network')
        expect(modules).to_have_text(['Module B'])  # A contradictory label cannot hide the known master.
        network.fill('')
        master.fill('notbrandmeister.network')
        expect(modules).to_have_text(['No eligible modules'])
        expect(editor.get_by_role('link', name='Browse BrandMeister talkgroups')).to_be_hidden()
        expect(save).to_be_disabled()
        master.fill('synthetic.amcomm.network')
        expect(modules).to_have_text(['Select an eligible module', 'Module A'])  # Match backend master-family recognition.
        network.fill('AMCOMM.NETWORK')
        expect(module).to_have_value('')
        expect(modules).to_have_text(['Select an eligible module', 'Module A'])
        expect(save).to_be_disabled()
        module.select_option('A')
        save.click()
        expect(editor).to_be_hidden()
        existing = page.evaluate('fixture.saves[0]')
        assert existing['network'] == 'amcomm.network' and existing['module'] == 'A'
        assert existing['settings'] == {'Network': 'AMCOMM.NETWORK', 'MasterAddress': 'synthetic.amcomm.network'}

        manager.get_by_role('button', name='Add client').click()
        add_network = editor.locator('#bm-edit-network')
        add_password = editor.locator('#bm-edit-password')
        expect(network).to_be_hidden()
        expect(add_network.locator('option')).to_have_text(['BrandMeister', 'AmComm', 'Custom MMDVM network'])
        add_network.select_option('amcomm.network')
        callsign = editor.get_by_label('Hotspot callsign', exact=True)
        expect(callsign).to_be_visible()
        expect(callsign).to_be_empty()
        callsign.fill('N0BBB')
        expect(editor.get_by_label('Master address', exact=True)).to_be_hidden()
        editor.locator('#bm-edit-tg').fill('678')
        add_password.fill('synthetic-discarded-add-password')
        add_network.select_option('brandmeister.network')
        expect(callsign).to_be_hidden()
        add_network.select_option('amcomm.network')
        expect(add_password).to_have_value('')
        callsign.fill('N0BBB')
        save.click()
        assert 'Enter the AmComm password' in dialogs[-1]
        assert page.evaluate('fixture.saves.length') == 1
        add_password.fill('synthetic-new-add-password')
        save.click()
        expect(editor).to_be_hidden()
        expect(add_password).to_have_value('')
        assert page.evaluate('fixture.saves[1]') == {
            'name': 'MMDVMClient.03', 'dmrid': '123456703', 'tg': '678', 'module': 'A',
            'ts': 2, 'enabled': True, 'create': True, 'network': 'amcomm.network',
            'revision': 'fixture-revision', 'bridge_password': 'synthetic-new-add-password', 'callsign': 'N0BBB',
        }
        # Both compatible modules have enabled mappings; expose a third for this add.
        page.evaluate("fixture.listState = {modules: 'ABC', compatible_modules: 'ABC'}")
        manager.get_by_role('button', name='Refresh bridges').click()
        manager.get_by_role('button', name='Add client').click()
        add_network.select_option('custom')
        expect(editor.locator('#bm-edit-module option')).to_have_text(['Module C'])
        expect(editor.locator('#bm-tg-directory')).to_be_hidden()
        editor.locator('#bm-edit-tg').fill('789')
        editor.get_by_label('Network identifier').fill('fixture-dmr')
        editor.get_by_label('Master address').fill('master.example.test')
        editor.get_by_label('Master UDP port').fill('62031')
        editor.get_by_label('Hotspot callsign').fill('N0BBB')
        add_password.fill('fixture-custom-secret')
        save.click()
        expect(editor).to_be_hidden()
        expect(add_password).to_have_value('')
        assert page.evaluate('fixture.saves[2]') == {
            'name': 'MMDVMClient.03', 'dmrid': '123456703', 'tg': '789', 'module': 'C',
            'ts': 2, 'enabled': True, 'create': True, 'network': 'custom',
            'revision': 'fixture-revision', 'bridge_password': 'fixture-custom-secret',
            'custom_network': 'fixture-dmr', 'master_address': 'master.example.test',
            'master_port': '62031', 'callsign': 'N0BBB',
        }
        print('[PASS] Network edits refilter modules; presets and custom adds have separate credential flows', flush=True)


def check_custom_module_isolation(browser):
    with browser.new_context() as context:
        custom = client('MMDVMClient.fixture', network='fixture-dmr')
        disabled = client(enabled=False, network='fixture-dmr')
        _, manager, _ = mount_editor(context, [disabled, custom])
        editor = manager.locator('#bm-edit-panel')
        modules = editor.locator('#bm-edit-module option')
        edit_client(manager)
        expect(modules).to_have_text(['Module A', 'Module B'])
        editor.get_by_label('Enabled', exact=True).check()
        expect(modules).to_have_text(['Select an eligible module', 'Module B'])
        expect(editor.get_by_role('button', name='Save & Apply')).to_be_disabled()
        manager.get_by_role('button', name='Add client').click()
        editor.locator('#bm-edit-network').select_option('amcomm.network')
        expect(modules).to_have_text(['Module B'])
        editor.get_by_label('Enabled', exact=True).uncheck()
        expect(modules).to_have_text(['Module A', 'Module B'])
        print('[PASS] Custom reservations match the enable and preset module choices', flush=True)


def check_legacy_known_host_custom_label(browser):
    with browser.new_context() as context:
        master = 'fixture.brandmeister.network'
        legacy = client(master=master, network='fixture-dmr', settings={
            'MasterAddress': master, 'Network': 'fixture-dmr',
        })
        preset = client('MMDVMClient.Preset', network='brandmeister.network')
        _, manager, _ = mount_editor(context, [legacy, preset])
        editor = manager.locator('#bm-edit-panel')
        edit_client(manager)
        expect(editor.locator('#bm-edit-module')).to_have_value('A')
        expect(editor.get_by_role('button', name='Save & Apply')).to_be_enabled()
        manager.get_by_role('button', name='Add client').click()
        editor.locator('#bm-edit-network').select_option('brandmeister.network')
        expect(editor.locator('#bm-edit-module option')).to_have_text(['Module B'])


def check_disabled_primary_network_edit(browser):
    with browser.new_context() as context:
        inherited = client('MMDVMClient.Inherited', master_override=False, network_override=False)
        independent = client('MMDVMClient.Independent', master_override=True, network_override=True)
        page, manager, _ = mount_editor(context, [client(enabled=False, settings={
            'MasterAddress': 'relay.example.test', 'Network': 'amcomm.network',
        }), inherited, independent])
        edit_client(manager)
        editor = manager.locator('#bm-edit-panel')
        network = editor.get_by_label('Network', exact=True)
        save = editor.get_by_role('button', name='Save & Apply')
        expect(save).to_be_enabled()
        network.fill('fixture-dmr')
        expect(save).to_be_disabled()
        expect(editor.locator('#bm-module-note')).to_contain_text('inheriting')
        editor.locator('#bm-edit-module').select_option('B')
        expect(save).to_be_disabled()
        network.fill('amcomm.network')
        expect(save).to_be_enabled()
        assert page.evaluate('fixture.saves') == []


def check_inherited_network_follows_master(browser):
    with browser.new_context() as context:
        address = 'relay.example.test'
        named_client_name = 'MMDVMClient.01'
        settings = {'Network': 'amcomm.network', 'MasterAddress': address}
        primary = client(enabled=False, settings=settings, network_override=True, master_override=True)
        named = client(named_client_name, dmrid=123456701, settings=settings,
                       network_override=False, master_override=False)
        page, manager, _ = mount_editor(context, [primary, named])
        editor = manager.locator('#bm-edit-panel')
        network = editor.get_by_label('Network', exact=True)
        master = editor.get_by_label('MasterAddress', exact=True)
        save = editor.get_by_role('button', name='Save & Apply', exact=True)

        edit_client(manager, named_client_name)
        expect(network).to_have_value('')
        expect(network).to_have_attribute('placeholder', 'Inherited: amcomm.network')
        expect(editor.get_by_role('link', name='Browse AmComm talkgroups')).to_be_visible()
        save.click()
        expect(editor).to_be_hidden()
        assert 'settings' not in page.evaluate('fixture.saves[0]')

        edit_client(manager, named_client_name)
        master.fill(address.upper())  # Adding an address override stops inheritance even on a case-only edit.
        expect(editor.get_by_text('No standard network identified.', exact=False)).to_be_visible()
        master.fill('new.master.brandmeister.network')
        expect(editor.get_by_role('link', name='Browse BrandMeister talkgroups')).to_be_visible()
        expect(network).to_have_value('')
        expect(network).to_have_attribute('placeholder', 'Inferred from master address')
        master.fill('unknown.example.test')
        expect(editor.get_by_text('No standard network identified.', exact=False)).to_be_visible()
        master.fill('new.master.brandmeister.network')
        save.click()
        expect(editor).to_be_hidden()
        assert page.evaluate('fixture.saves[1].settings') == {'MasterAddress': 'new.master.brandmeister.network'}

        edit_client(manager, named_client_name)
        network.fill('amcomm.network')  # Explicitly pin the network even though it is the effective value.
        save.click()
        expect(editor).to_be_hidden()
        assert page.evaluate('fixture.saves[2].settings') == {'Network': 'amcomm.network'}
        print('[PASS] Inherited network stays blank and follows master changes without stamping an override', flush=True)


def check_clearing_network_override_restores_inheritance(browser):
    with browser.new_context() as context:
        address = 'relay.example.test'
        page, manager, _ = mount_editor(context, [
            client(enabled=False, settings={'Network': 'amcomm.network', 'MasterAddress': address},
                   network_override=True, master_override=True),
            client('MMDVMClient.01', dmrid=123456701, network='brandmeister.network',
                   settings={'Network': 'brandmeister.network', 'MasterAddress': address},
                   network_override=True, master_override=False),
        ])
        edit_client(manager, 'MMDVMClient.01')
        editor = manager.locator('#bm-edit-panel')
        network = editor.get_by_label('Network', exact=True)
        expect(network).to_have_value('brandmeister.network')
        network.fill('')
        expect(editor.get_by_role('link', name='Browse AmComm talkgroups')).to_be_visible()
        editor.get_by_role('button', name='Save & Apply', exact=True).click()
        expect(editor).to_be_hidden()
        assert page.evaluate('fixture.saves[0].settings') == {'Network': ''}
        print('[PASS] Clearing an explicit network override restores primary inheritance', flush=True)


def check_saved_mapping_survives_unknown_network(browser):
    for modern in (True, False):
        with browser.new_context() as context:
            saved = client(network='private.example.test', master='private.example.test',
                           settings={'Network': '', 'MasterAddress': 'private.example.test'})
            if modern:
                saved.update(network_override=False, master_override=True)
            page, manager, _ = mount_editor(context, [
                saved,
                client('MMDVMClient.01', dmrid=123456701, network='amcomm.network'),
            ])
            edit_client(manager)
            editor = manager.locator('#bm-edit-panel')
            module = editor.locator('#bm-edit-module')
            save = editor.get_by_role('button', name='Save & Apply', exact=True)
            expect(module).to_have_value('A')
            save.click()
            expect(editor).to_be_hidden()
            assert page.evaluate('fixture.saves[0].module') == 'A'

            edit_client(manager)
            editor.get_by_label('MasterAddress', exact=True).fill('other-private.example.test')
            expect(module).to_have_value('')
            expect(module.locator('option')).to_have_text(['Select an eligible module', 'Module B'])
            expect(save).to_be_disabled()
    print('[PASS] Unchanged private networks preserve saved mappings, including older bm_list replies', flush=True)


def leave_admin_and_finish_request(page):
    page.evaluate('''async () => {
        URF.pages.admin.unmount();
        document.getElementById('fixture').replaceChildren();
        fixture.resume();
        await new Promise(requestAnimationFrame);
    }''')


def check_save_applies_after_leaving_admin(browser):
    for restart_required, pending, expected in (
        (False, True, ['bm_save', 'bm_list', 'config_reload']),
        (True, True, ['bm_save', 'bm_list']),
        (False, False, ['bm_save', 'bm_list']),
    ):
        with browser.new_context() as context:
            page, manager, _ = mount_editor(context, [client(settings={})])
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            edit_client(manager)
            page.evaluate('''listState => Object.assign(fixture, {commands: [], delay: 'bm_save', listState})''',
                          {'pending': pending, 'restart_required': restart_required})
            manager.get_by_role('button', name='Save & Apply', exact=True).click()
            page.wait_for_function('typeof fixture.resume === "function"')
            leave_admin_and_finish_request(page)
            assert expected == page.evaluate('fixture.commands')
            assert errors == []
    print('[PASS] A save after navigation still applies reloadable changes, without touching detached UI', flush=True)


def check_late_refresh_ignores_unmounted_admin(browser):
    for command, button, expected in (
        ('status', 'Refresh bridges', ['status']),
        ('bm_list', 'Refresh bridges', ['status', 'bm_list']),
        ('bm_pause', 'Pause', ['bm_pause']),
    ):
        with browser.new_context() as context:
            page, manager, _ = mount_editor(context, [client()], runtime=[{'name': 'MMDVMClient'}])
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            expect(manager.get_by_role('button', name='Pause', exact=True)).to_be_visible()
            page.evaluate('delay => Object.assign(fixture, {commands: [], delay})', command)
            manager.get_by_role('button', name=button, exact=True).click()
            page.wait_for_function('typeof fixture.resume === "function"')
            leave_admin_and_finish_request(page)
            assert expected == page.evaluate('fixture.commands')
            assert errors == []
    print('[PASS] In-flight refreshes and bridge callbacks stop updating Admin after navigation', flush=True)


def check_mmdvm_module_picker(browser):
    """Run the offline DMR manager checks from the existing native CI entry point."""
    check_existing_settings_round_trip(browser)
    check_legacy_timeslot_spelling(browser)
    check_secret_inputs_are_write_only(browser)
    check_endpoint_change_notes_and_write_only_password(browser)
    check_incomplete_client_can_stay_disabled(browser)
    check_settings_drive_network_filter(browser)
    check_inherited_network_follows_master(browser)
    check_clearing_network_override_restores_inheritance(browser)
    check_saved_mapping_survives_unknown_network(browser)
    check_save_applies_after_leaving_admin(browser)
    check_late_refresh_ignores_unmounted_admin(browser)
    check_mmdvm_module_permissions(browser)


if __name__ == '__main__':
    with sync_playwright() as playwright:
        with playwright.chromium.launch(headless=True) as browser:
            check_disabled_primary_network_edit(browser)
            check_legacy_known_host_custom_label(browser)
            check_custom_module_isolation(browser)
            check_mmdvm_module_picker(browser)
