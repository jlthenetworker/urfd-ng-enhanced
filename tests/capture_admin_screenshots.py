"""Capture README Admin screenshots from the disposable review reflector.

Runs only on a GitHub-hosted runner after the native install (fixture
URF999, modules ABC, loopback only). Read-only: it signs in, opens sections
and fills unsaved demo values, but never saves. It refuses to write any image
while a password value is present on the page, and never prints credentials.
"""
import configparser
import os
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright, expect, Error as PlaywrightError

INI = Path('/usr/local/etc/urfd-ng/urfd.ini')
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else 'admin-screenshots')
BASE = 'http://127.0.0.1:8080/'
WIDTH = 1440


def require(value, message):
    if not value:
        raise RuntimeError(message)


def main():
    require(os.geteuid() == 0 and os.environ.get('GITHUB_ACTIONS') == 'true' and
            os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted', 'Disposable hosted runner only')
    original = INI.read_bytes()
    require(b'Callsign = URF999\n' in original and b'IPv4Binding = 127.0.0.1\n' in original,
            'Unexpected fixture')
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(original.decode())
    secret = cfg['Admin']['Password']
    require(len(secret) >= 8, 'Fixture admin password unavailable')
    OUT.mkdir(parents=True, exist_ok=True)

    def guard(page):
        # Every password input must be empty, and the secret must not appear
        # anywhere in rendered text or any form value.
        leaked = page.evaluate('''(s) => {
            const bad = [];
            for (const e of document.querySelectorAll('input, textarea, select')) {
                if (e.type === 'password' && e.value !== '') bad.push(e.id || e.name || 'password');
                else if ((e.value || '').includes(s)) bad.push(e.id || e.name || e.tagName);
            }
            if ((document.body.innerText || '').includes(s)) bad.push('page text');
            return bad;
        }''', secret)
        require(not leaked, 'Password value present on page; refusing screenshot: ' + ', '.join(leaked))

    def shoot(page, name, locator=None, full=False):
        guard(page)
        path = OUT / (name + '.png')
        if locator is not None:
            locator.scroll_into_view_if_needed()
            locator.screenshot(path=str(path), animations='disabled')
        else:
            page.screenshot(path=str(path), full_page=full, animations='disabled')
        print('[SHOT]', path.name, flush=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
        context = browser.new_context(viewport={'width': WIDTH, 'height': 900}, device_scale_factor=2,
                                      color_scheme='light')
        page = context.new_page()
        page.set_default_timeout(30000)
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(BASE) else route.abort())
        page.goto(BASE + '?show=admin', wait_until='domcontentloaded')
        page.wait_for_function('window.URF && URF.state.connected')
        login = page.locator('#admin-login')
        content = page.locator('#admin-content')
        expect(login).to_be_visible()
        # Sign-in form with empty fields (password field shown, no value).
        guard(page)
        shoot(page, 'admin-00-sign-in', login)
        page.locator('#admin-user').fill(cfg['Admin']['User'])
        page.locator('#admin-password').fill(secret)
        login.get_by_role('button', name='Sign in', exact=True).click()
        expect(content).to_be_visible(timeout=30000)
        expect(page.locator('#admin-password')).to_have_value('')
        page.wait_for_timeout(3000)  # let the first list refresh settle

        shoot(page, 'admin-01-overview')

        # Unsaved demo values only: nothing here is submitted.
        demo = {
            '#whitelist-callsign': 'N0CALL',
            '#whitelist-note': 'Example entry',
        }
        def usable(field):
            # Demo values are cosmetic; skip fields the page keeps disabled.
            return field.count() == 1 and field.is_visible() and field.is_editable()

        for selector, value in demo.items():
            field = page.locator(selector)
            if usable(field):
                field.fill(value, timeout=5000)
        peers = page.locator('#sec-urf-peers')
        for field_id, value in (('urf-peer-callsign', 'URF123'), ('urf-peer-address', 'peer.example.org')):
            field = peers.locator('#' + field_id)
            if usable(field):
                field.fill(value, timeout=5000)
            else:
                print('[SKIP] demo value for', field_id, '(not editable)', flush=True)
        for letter in 'AB':
            box = peers.get_by_role('checkbox', name='Module ' + letter, exact=True)
            if box.count() == 1 and box.is_visible() and box.is_enabled():
                box.check(timeout=5000)

        # Expand every collapsed section in the general configuration editor.
        general = page.locator('#sec-general-config')
        for summary in general.locator('details > summary').all():
            if summary.is_visible() and not summary.evaluate('(e) => e.parentElement.open'):
                summary.click(timeout=5000)

        anchors = page.locator('nav.admin-index a').evaluate_all(
            'links => links.map(a => [a.getAttribute("href").slice(1), a.textContent.trim()])')
        if not anchors:
            anchors = page.locator('#admin-content [id^="sec-"]').evaluate_all(
                'els => els.map(e => [e.id, (e.querySelector("h2,h3") || e).textContent.trim().slice(0, 40)])')
        print('[INFO] sections:', ', '.join(a[0] for a in anchors), flush=True)
        for index, (section_id, label) in enumerate(anchors, start=2):
            section = page.locator('#' + section_id)
            if section.count() != 1 or not section.is_visible():
                print('[SKIP]', section_id, 'hidden', flush=True)
                continue
            slug = ''.join(c if c.isalnum() else '-' for c in label.lower()).strip('-')[:40]
            try:
                shoot(page, 'admin-%02d-%s' % (index, slug), section)
            except PlaywrightError as error:  # never swallows the password guard
                print('[SKIP]', section_id, type(error).__name__, flush=True)

        # Whole page for reference and selection.
        shoot(page, 'admin-99-full-page', full=True)
        browser.close()
    require(INI.read_bytes() == original, 'Screenshot capture changed urfd.ini')
    print('[PASS] Captured Admin screenshots without password values', flush=True)


if __name__ == '__main__':
    main()
