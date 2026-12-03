#!/usr/bin/env python3
"""Browser gate for the locked unit stats panel."""
import json, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8768'
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else 'output')
OUT.mkdir(parents=True, exist_ok=True)
passed = failed = 0

def check(name, value, detail=''):
    global passed, failed
    ok = bool(value)
    print(('PASS ' if ok else 'FAIL ') + name + ((' — ' + detail) if detail else ''))
    passed += ok
    failed += not ok

def unit_payload():
    return {
        'set_no': 701, 'unit': 'AMP 701', 'name': 'Dex',
        'live': {'line': 'Western', 'speed_kmh': 42.5, 'to': 'Swanson', 'cars': 3},
        'archive': {
            'enabled': True, 'known': True, 'obs': 1234,
            'first_ts': 1700000000, 'last_ts': 1700864000,
            'coverage': {'first_ts': 1700000000, 'last_ts': 1700864000, 'calendar_days': 10},
            'days_active': 8, 'trips': 12,
            'top_speed': {'kmh': 98.2, 'ts': 1700500000, 'near': 'Newmarket'},
            'days': [{'day': '2023-11-14', 'fixes': 40}, {'day': '2023-11-15', 'fixes': 80}],
        },
        'labels': ['AMP701'], 'reports': [],
    }

def main():
    global passed, failed
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        for viewport, mobile in [({'width':390, 'height':844}, True), ({'width':1280, 'height':800}, False)]:
            ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
            page = ctx.new_page()
            errors = []
            state = {'authenticated': False, 'username': None, 'needs_username': False, 'rides': 0, 'rank': None}
            progress = []
            def api(route):
                u = route.request.url
                if u.endswith('/api/auth/me'):
                    route.fulfill(json=state)
                elif u.endswith('/api/fleet/progress'):
                    route.fulfill(json={'authenticated': state['authenticated'], 'set_nos': progress})
                elif '/api/fleet/701' in u:
                    route.fulfill(json=unit_payload())
                elif u.endswith('/api/fleet'):
                    route.fulfill(json={'units': [], 'live_count': 0, 'archive': True})
                else:
                    route.fulfill(json={})
            page.route('**/api/**', api)
            page.on('pageerror', lambda e: errors.append('pageerror:' + str(e)))
            page.on('console', lambda m: errors.append('console:' + m.text) if m.type == 'error' else None)
            page.goto(BASE + '/?test=1')
            page.wait_for_timeout(150)

            page.evaluate("openUnit('701')")
            page.wait_for_function("() => document.querySelector('#fubody').innerText.toLowerCase().includes('unlock its stats')", timeout=3000)
            page.wait_for_timeout(100)
            text = page.locator('#fubody').inner_text()
            lower = text.lower()
            check(f'{"mobile" if mobile else "desktop"} signed-out teaser', 'unlock its stats' in lower and 'sign in and ride am 701' in lower)
            check(f'{"mobile" if mobile else "desktop"} signed-out hides archive stats', 'in the archive' not in lower and 'fixes per day' not in lower and 'top speed' not in lower)
            check(f'{"mobile" if mobile else "desktop"} signed-out keeps live and reports', 'right now' in lower and 'reports' in lower)
            check(f'{"mobile" if mobile else "desktop"} signed-out ride button signs in', page.locator('#furidden').inner_text() == 'Sign in' and not page.locator('#furidden').is_hidden())
            check(f'{"mobile" if mobile else "desktop"} signed-out hides coverage', page.locator('#fucover').is_hidden())
            page.screenshot(path=str(OUT / f'dex-locked-out-{"mobile" if mobile else "desktop"}.png'), full_page=True)

            state.update(authenticated=True, username='@rider')
            progress = []
            page.reload(); page.wait_for_timeout(120)
            page.evaluate("openUnit('701')")
            page.wait_for_function("() => document.querySelector('#fubody').innerText.toLowerCase().includes('unlock its stats')", timeout=3000); page.wait_for_timeout(100)
            text = page.locator('#fubody').inner_text()
            lower = text.lower()
            check(f'{"mobile" if mobile else "desktop"} signed-in locked teaser', 'unlock its stats' in lower and 'ride am 701' in lower)
            check(f'{"mobile" if mobile else "desktop"} signed-in ride button starts ride', page.locator('#furidden').inner_text() == "I'm on a train")
            check(f'{"mobile" if mobile else "desktop"} signed-in still hides advanced stats', 'top speed' not in lower and 'fixes per day' not in lower)

            progress = ['701']
            page.reload(); page.wait_for_timeout(120)
            page.evaluate("openUnit('701')")
            page.wait_for_function("() => document.querySelector('#fubody').innerText.toLowerCase().includes('top speed')", timeout=3000); page.wait_for_timeout(100)
            text = page.locator('#fubody').inner_text()
            lower = text.lower()
            check(f'{"mobile" if mobile else "desktop"} ridden unlocks without Fleet', 'in the archive' in lower and 'top speed' in lower and 'fixes per day' in lower)
            check(f'{"mobile" if mobile else "desktop"} ridden shows coverage and hides action', page.evaluate("!document.getElementById('fucover').hidden && document.getElementById('furidden').hidden"))
            page.screenshot(path=str(OUT / f'dex-unlocked-{"mobile" if mobile else "desktop"}.png'), full_page=True)
            check(f'{"mobile" if mobile else "desktop"} no browser errors', not errors, '; '.join(errors))
            ctx.close()
        browser.close()
    print(f'{passed} passed, {failed} failed')
    return 1 if failed else 0

if __name__ == '__main__':
    raise SystemExit(main())
