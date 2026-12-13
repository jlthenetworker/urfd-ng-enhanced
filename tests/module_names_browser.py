"""The Modules page updates names from the existing socket without a reload."""
import json
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DASHBOARD = Path(__file__).resolve().parents[1] / 'source' / 'dashboard'


def check_module_names(browser):
    with browser.new_context() as context:
        page = context.new_page()
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))

        def local_file(route):
            path = urlsplit(route.request.url).path
            if path == '/':
                route.fulfill(path=DASHBOARD / 'index.html')
            elif path in {'/js/dashboard.js', '/js/countries.js', '/js/admin.js', '/css/dashboard.css'}:
                route.fulfill(path=DASHBOARD / path.lstrip('/'))
            else:
                route.abort()

        def send(connection, event, payload):
            connection.send(json.dumps({'event_type': event, 'payload': payload}))

        sockets = []

        def connect(connection):
            sockets.append(connection)
            send(connection, 'initial_connect', {
                'reflector': {'name': 'URF999'},
                'modules': [{'name': 'A', 'description': 'Old A'}, {'name': 'B', 'description': 'Old B'}]
            })

        page.route('**/*', local_file)
        page.route_web_socket('ws://fixture.test/ws', connect)
        page.goto('http://fixture.test/?show=modules')
        table = page.locator('#mod-body table')
        expect(table).to_contain_text('Old A')
        expect(table).to_contain_text('Old B')
        send(sockets[0], 'state_snapshot', {'module_descriptions': {'A': 'New <Module>', 'Z': 'Unknown'}})
        expect(table).to_contain_text('New <Module>')
        expect(table).to_contain_text('Old B')
        expect(table).not_to_contain_text('Unknown')
        send(sockets[0], 'state_snapshot', {'transcoded': ''})
        expect(table).to_contain_text('New <Module>')
        assert len(sockets) == 1 and not errors, errors
        print('[PASS] Open Modules page updates names without reconnecting; older snapshots remain compatible', flush=True)


if __name__ == '__main__':
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        check_module_names(browser)
