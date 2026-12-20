"""Mounted Chromium regression for Reflector configuration (no service access)."""
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

DASHBOARD = Path(__file__).resolve().parents[1] / 'source/dashboard'


@contextmanager
def mounted_admin(browser):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.set_default_timeout(3000)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('**/*', lambda route: route.fulfill(
            content_type='text/html', body='<main id="fixture"></main>'
        ) if route.request.url == 'https://reflector.test/' else route.abort())
        page.goto('https://reflector.test/')
        page.clock.install()
        page.add_style_tag(path=DASHBOARD / 'css/dashboard.css')
        page.evaluate('''() => {
            sessionStorage.setItem('urf-admin-token', 'fixture-token');
            const fixture = window.fixture = {
                calls: [], revision: 'r1', runningName: 'Original A', savedName: 'Original A',
                draft: null, draftRevision: '', draftSequence: 0, backupReplies: [],
                remount() {
                    URF.pages.admin.unmount();
                    const el = document.createElement('main');
                    el.id = 'fixture';
                    document.getElementById(el.id).replaceWith(el);
                    URF.pages.admin.mount(el);
                }
            };
            window.URF = {h: String, state: {connected: true}, pages: {}, onOpen: [], onClose: [],
                async request(command, data) {
                    fixture.calls.push({command, data});
                    const ok = {status: 'ok', revision: fixture.revision};
                    if (command === 'general_config_list') return {...ok,
                        draft_exists: fixture.draft !== null, draft_revision: fixture.draftRevision,
                        groups: [{section: 'Modules', settings: [
                            {key: 'Modules', value: 'AB', policy: 'restart'},
                            {key: 'DescriptionA', value: fixture.savedName, policy: 'live'},
                            {key: 'DescriptionB', value: 'Original B', policy: 'live'},
                            {key: 'ProtocolsA', value: 'M17,MMDVM', policy: 'live'}
                        ]}], running_module_descriptions: {A: fixture.runningName, B: 'Original B'},
                        running_module_protocols: {A: ['M17', 'MMDVM']}};
                    if (command === 'general_config_edit' && data.action === 'apply') {
                        const restartSave = data.changes.some(c => c.key === 'Modules');
                        const name = data.changes.find(c => c.key === 'DescriptionA');
                        if (name) fixture.savedName = name.value;
                        return {...ok, revision: fixture.revision = 'r2', restart_required: restartSave,
                            message: restartSave ? 'Saved and backed up. Restart the reflector to apply these settings.' : 'Reload requested'};
                    }
                    if (command === 'general_config_edit' && data.action === 'load') return {...ok, changes: fixture.draft};
                    if (command === 'general_config_edit' && ['stage', 'discard'].includes(data.action)) {
                        if (data.draft_revision !== fixture.draftRevision) {
                            return {status: 'error', message: 'Saved draft changed. Refresh saved settings before trying again.'};
                        }
                        if (data.action === 'discard') {
                            fixture.draft = null;
                            fixture.draftRevision = '';
                            return {...ok, message: 'Draft discarded'};
                        }
                        fixture.draft = data.changes;
                        fixture.draftRevision = 'stage-' + ++fixture.draftSequence;
                        return {...ok, message: 'Draft saved separately', draft_revision: fixture.draftRevision};
                    }
                    if (command === 'general_config_backups') {
                        return new Promise(resolve => fixture.backupReplies.push(resolve));
                    }
                    if (command === 'bm_list') return {...ok, modules: 'AB', clients: []};
                    return ok;
                }
            };
        }''')
        page.add_script_tag(path=DASHBOARD / 'js/admin.js')
        page.evaluate("URF.pages.admin.mount(document.getElementById('fixture'))")
        yield page, errors
    finally:
        context.close()


def check_general_config(browser):
    with mounted_admin(browser) as (page, errors):
        config = page.locator('#sec-general-config')
        status = config.locator('#general-config-note')
        expect(config).to_be_visible()
        save = config.get_by_role('button', name='Save changes', exact=True)
        expect(save).to_be_visible()
        advanced = config.locator('#general-config-advanced')
        expect(advanced).to_have_js_property('open', False)
        expect(config.get_by_role('button', name='Validate', exact=True)).to_be_hidden()
        expect(config.get_by_role('button', name='Load draft', exact=True)).to_be_hidden()
        config.get_by_text('Modules', exact=True).filter(visible=True).first.click()
        config.get_by_role('textbox', name='DescriptionA', exact=True).fill('Renamed & live')
        dialogs = []
        confirm = [False]
        def handle_dialog(dialog):
            dialogs.append(dialog.message)
            if confirm[0]:
                dialog.accept()
            else:
                dialog.dismiss()
        page.on('dialog', handle_dialog)
        save.click()
        requests = page.evaluate("fixture.calls.filter(c => c.command === 'general_config_edit')")
        assert [c['data'] for c in requests] == [{
            'action': 'apply', 'revision': 'r1', 'changes': [
                {'section': 'Modules', 'key': 'DescriptionA', 'value': 'Renamed & live'}
            ]
        }]
        assert not dialogs, dialogs
        expect(status).not_to_contain_text('Changes are live')
        page.evaluate("fixture.runningName = fixture.savedName")
        page.clock.run_for(1100)
        expect(status).to_contain_text('Changes are live')
        page.evaluate('''() => {
            fixture.draft = [{section: 'Modules', key: 'DescriptionA', value: 'Saved name'}];
            fixture.draftRevision = 'saved-name';
        }''')
        config.get_by_role('button', name='Refresh saved settings').click()
        config.get_by_role('button', name='Load draft', exact=True).click()
        name = config.get_by_role('textbox', name='DescriptionA', exact=True)
        expect(name).to_be_visible()
        expect(name).to_have_value('Saved name')
        expect(status).to_contain_text('Nothing applied')
        membership = config.get_by_role('checkbox', name='Enable module C', exact=True)
        membership.check()
        count = page.evaluate("fixture.calls.filter(c => c.command === 'general_config_edit').length")
        confirm[0] = False
        save.click()
        expect(name).to_have_value('Saved name')
        assert 'restart' in dialogs[-1].lower(), dialogs
        assert count == page.evaluate("fixture.calls.filter(c => c.command === 'general_config_edit').length")
        name.fill('Renamed & live')
        confirm[0] = True
        save.click()
        expect(status).to_contain_text('Restart the reflector')
        last = page.evaluate("fixture.calls.filter(c => c.command === 'general_config_edit').at(-1).data")
        assert last['action'] == 'apply', last
        assert sorted(c['key'] for c in last['changes']) == ['DescriptionA', 'Modules'], last
        assert 'live settings in this save also wait' in dialogs[-1].lower(), dialogs
        assert page.evaluate('fixture.savedName') == 'Renamed & live'
        assert not errors, errors
        print('[PASS] One-click live save, running readback, draft recovery and restart-required save to active INI', flush=True)


def check_backup_navigation(browser):
    with mounted_admin(browser) as (page, errors):
        config = page.locator('#sec-general-config')
        history = config.get_by_role('button', name='Backup history')
        save = config.get_by_role('button', name='Save changes', exact=True)
        host = config.locator('#general-backups')
        note = config.locator('#general-config-note')
        name = config.get_by_role('textbox', name='DescriptionA', exact=True)
        unrelated = config.get_by_role('textbox', name='DescriptionB', exact=True)
        dialogs = []

        def dismiss(dialog):
            dialogs.append(dialog.message)
            dialog.dismiss()

        page.on('dialog', dismiss)

        def open_advanced():
            config.locator('#general-config-advanced summary').click()

        def open_modules():
            config.locator('#general-config-groups summary').get_by_text('Modules', exact=True).click()

        def resolve_backup(index, response):
            page.evaluate('([index, response]) => fixture.backupReplies[index](response)', [index, response])

        backup_list = {'status': 'ok', 'backups': [{'id': 'saved-backup', 'timestamp': 1}]}
        preview_result = {'status': 'ok', 'changes': [
            {'section': 'Modules', 'key': 'DescriptionA', 'value': 'Name from backup'}
        ]}
        open_advanced()
        history.click()
        pending_list_was_busy = save.is_disabled()
        page.evaluate('fixture.remount()')
        expect(save).to_be_enabled()
        resolve_backup(0, {'status': 'error', 'code': 'auth', 'message': 'Old session expired'})
        expect(save).to_be_visible()
        assert page.evaluate("sessionStorage.getItem('urf-admin-token')") == 'fixture-token'
        assert pending_list_was_busy, 'Backup history left save enabled while pending'

        open_advanced()
        history.click()
        resolve_backup(1, backup_list)
        preview = host.get_by_role('button', name='Preview', exact=False)
        preview.click()
        expect(save).to_be_disabled()
        page.evaluate('fixture.remount()')
        open_modules()
        unrelated.fill('Keep this new mount edit')
        open_advanced()
        history.click()
        resolve_backup(2, preview_result)
        expect(name).to_have_value('Original A')
        expect(unrelated).to_have_value('Keep this new mount edit')
        expect(note).to_have_text('')
        expect(save).to_be_disabled()
        expect(host).to_contain_text('Loading backup history')

        resolve_backup(3, backup_list)
        preview.click()
        expect(save).to_be_disabled()
        expect(config.locator('#general-config-groups')).to_have_js_property('inert', True)
        resolve_backup(4, preview_result)
        expect(name).to_have_value('Name from backup')
        expect(unrelated).to_have_value('Keep this new mount edit')
        expect(note).to_contain_text('Nothing applied')
        expect(save).to_be_enabled()
        assert not dialogs, dialogs

        name.fill('Overlapping unsaved edit')
        preview.click()
        resolve_backup(5, preview_result)
        expect(note).to_contain_text('Nothing loaded')
        expect(name).to_have_value('Overlapping unsaved edit')
        expect(unrelated).to_have_value('Keep this new mount edit')
        assert len(dialogs) == 1 and 'Other edits will stay' in dialogs[0], dialogs
        assert not errors, errors
        print('[PASS] Deferred backup history and preview across navigation; targeted preview preserves edits', flush=True)


def check_conditional_drafts(browser):
    with mounted_admin(browser) as (page, errors):
        config = page.locator('#sec-general-config')
        note = config.locator('#general-config-note')
        save = config.get_by_role('button', name='Save changes', exact=True)
        refresh = config.get_by_role('button', name='Refresh saved settings')
        load = config.get_by_role('button', name='Load draft', exact=True)
        discard = config.get_by_role('button', name='Discard draft', exact=True)
        modules = config.locator('#general-config-groups summary').get_by_text('Modules', exact=True)
        membership = config.get_by_role('checkbox', name='Enable module C', exact=True)
        dialogs = []
        advanced = config.locator('#general-config-advanced')

        def stage():
            if not advanced.evaluate('e => e.open'):
                advanced.locator('summary').click()
            config.get_by_role('button', name='Stage draft', exact=True).click()

        def accept(dialog):
            dialogs.append(dialog.message)
            dialog.accept()

        def writes():
            return page.evaluate("fixture.calls.filter(c => c.command === 'general_config_edit').map(c => c.data)")

        def concurrent_draft(token):
            page.evaluate('''token => {
                fixture.draft = [{section: 'Modules', key: 'DescriptionB', value: 'Other operator'}];
                fixture.draftRevision = token;
            }''', token)

        page.on('dialog', accept)
        expect(load).to_be_hidden()
        modules.click()
        membership.check()
        concurrent_draft('other-1')
        stage()
        expect(note).to_contain_text('Refresh saved settings')
        expect(membership).to_be_checked()
        expect(load).to_be_hidden()
        assert not dialogs, dialogs
        assert writes() == [{'action': 'stage', 'revision': 'r1', 'draft_revision': '', 'changes': [
            {'section': 'Modules', 'key': 'Modules', 'value': 'ABC'}
        ]}], writes()

        refresh.click()
        expect(load).to_be_visible()
        modules.click()
        membership.check()
        stage()
        expect(note).to_contain_text('Draft saved separately')
        assert 'replace' in dialogs[-1].lower(), dialogs
        assert writes()[-1]['draft_revision'] == 'other-1', writes()

        concurrent_draft('other-2')
        discard.click()
        expect(note).to_contain_text('Refresh saved settings')
        expect(membership).to_be_checked()
        assert writes()[-1] == {'action': 'discard', 'revision': 'r1', 'draft_revision': 'stage-1', 'changes': []}, writes()
        assert [w['action'] for w in writes()] == ['stage', 'stage', 'discard'], writes()
        assert page.evaluate('fixture.draftRevision') == 'other-2'

        refresh.click()
        discard.click()
        expect(note).to_contain_text('Draft discarded')
        expect(load).to_be_hidden()
        assert writes()[-1]['draft_revision'] == 'other-2', writes()
        modules.click()
        membership.check()
        dialogs.clear()
        stage()
        expect(note).to_contain_text('Draft saved separately')
        assert writes()[-1]['draft_revision'] == '', writes()
        assert not dialogs, dialogs
        assert not errors, errors
        print('[PASS] Conditional draft create, replace, discard and conflict without automatic retries', flush=True)


if __name__ == '__main__':
    with sync_playwright() as playwright:
        with playwright.chromium.launch(headless=True) as browser:
            check_conditional_drafts(browser)
            check_general_config(browser)
            check_backup_navigation(browser)
