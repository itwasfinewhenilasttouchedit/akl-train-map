#!/usr/bin/env python3
"""Browser gate for the ride PROBE phase (2026-12-08 ride-match fix).

Checks, against a local server with /api/** route-mocked:
  * the probe copy is "Matching to live train data — can take up to a minute.
    Keep this screen open." and the old "Usually 15–30 seconds" is gone;
  * ONE probe per probe interval (the GPS callback used to fire two);
  * need_more keeps the ride going past the one-minute mark (copy switches to
    the "still matching / up to 3 minutes" note) instead of failing;
  * exactly one final submit at the cap, whose error is shown without a
    second POST; and a late match after the minute mark still lands on the
    candidate picker.
Timings are scaled with the ?test=1 hooks (__RIDE_MIN_S/EVERY/SOFT/CAP).

Usage: shot_ride_probe.py [BASE] [OUTDIR]
"""
import json, sys
from pathlib import Path
from playwright.sync_api import sync_playwright
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shot_account import geo_script

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8763'
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else 'output/shot_ride_probe')
OUT.mkdir(parents=True, exist_ok=True)
COPY = 'Matching to live train data — can take up to a minute. Keep this screen open.'
passed = failed = 0


def check(name, ok, detail=''):
    global passed, failed
    print(('PASS ' if ok else 'FAIL ') + name + ((' — ' + str(detail)) if detail and not ok else ''))
    passed += bool(ok); failed += not ok


def run(browser, viewport, mobile, tag):
    ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
    page = ctx.new_page()
    # first probe at 1 s, then every 1 s; "after a minute" note at 3 s; final at 6 s.
    page.add_init_script("window.__RIDE_MIN_S=1;window.__RIDE_EVERY_S=1;window.__RIDE_SOFT_S=3;window.__RIDE_CAP_S=6;")
    page.add_init_script(geo_script())
    calls = []; state = {'mode': 'lag'}

    def api(route):
        u = route.request.url
        if u.endswith('/api/auth/me'):
            route.fulfill(json={'authenticated': True, 'username': '@rider', 'needs_username': False, 'rides': 0, 'rank': 4})
        elif u.endswith('/api/auth/rides'):
            route.fulfill(json={'authenticated': True, 'rides': []})
        elif u.endswith('/api/ride/verify'):
            body = json.loads(route.request.post_data)
            calls.append((page.evaluate('(Date.now()-RIDE_STARTED)/1000'), bool(body.get('final')), len(body['samples'])))
            if state['mode'] == 'late' and len(calls) >= 5:
                route.fulfill(json={'ok': True, 'token': 't', 'candidates': [
                    {'set_no': 593, 'unit_label': 'AMP 593', 'destination': 'Swanson', 'coupled_with': [932]},
                    {'set_no': 932, 'unit_label': 'AMP 932', 'destination': 'Swanson', 'coupled_with': [593]}]})
            elif body.get('final'):
                route.fulfill(status=400, json={'ok': False, 'reason': 'no_train_nearby', 'message': 'no live train matches this track'})
            else:
                route.fulfill(json={'ok': False, 'reason': 'need_more', 'underlying': 'awaiting_feed', 'message': COPY})
        elif u.endswith('/api/fleet/progress'):
            route.fulfill(json={'authenticated': True, 'set_nos': []})
        elif '/api/fleet' in u:
            route.fulfill(json={'units': [], 'entries': []})
        else:
            route.continue_()

    page.route('**/api/**', api)
    page.goto(BASE + '/?test=1'); page.wait_for_timeout(400)

    def start():
        calls.clear()
        page.evaluate('openRide()'); page.click('#ridstart')

    start(); page.wait_for_timeout(600)
    note = page.locator('#ridnote').inner_text()
    body = page.locator('#ridebody').inner_text()
    check(f'{tag}: probe copy exact', note == COPY, note)
    check(f'{tag}: old "15–30 seconds" copy gone', '15–30' not in body and '15-30' not in body, body)
    page.screenshot(path=str(OUT / f'{tag}-probe.png'), full_page=True)
    page.wait_for_timeout(3000)  # past SOFT=3
    check(f'{tag}: still probing after the "minute" mark', page.locator('#ridprogress').count() == 1)
    late = page.locator('#ridnote').inner_text()
    check(f'{tag}: late note says up to 3 minutes', 'up to 3 minutes' in late and 'Keep this screen open' in late, late)
    page.screenshot(path=str(OUT / f'{tag}-late.png'), full_page=True)
    page.wait_for_timeout(3200)  # past CAP=6
    probes = [c for c in calls if not c[1]]; finals = [c for c in calls if c[1]]
    secs = [int(c[0]) for c in probes]
    check(f'{tag}: one probe per interval (no double send)', len(secs) == len(set(secs)) and 3 <= len(probes) <= 6, calls)
    check(f'{tag}: probes kept going past the soft mark', any(c[0] >= 3 for c in probes), calls)
    check(f'{tag}: exactly one final submit, at the cap', len(finals) == 1 and finals[0][0] >= 6, calls)
    txt = page.locator('#ridebody').inner_text()
    check(f'{tag}: final error shown with retry', 'no live train matches this track' in txt and page.locator('#ridretry').count() == 1, txt)
    n = len(calls); page.wait_for_timeout(1500)
    check(f'{tag}: nothing sent after the final answer', len(calls) == n, calls)
    page.screenshot(path=str(OUT / f'{tag}-final-error.png'), full_page=True)
    # A match that only arrives after the minute mark still reaches the picker.
    state['mode'] = 'late'; calls.clear(); page.click('#ridretry'); page.wait_for_timeout(6500)
    txt = page.locator('#ridebody').inner_text()
    check(f'{tag}: late match shows the set picker', 'Which set are you in?' in txt and page.locator('.ride-candidate').count() == 2, txt)
    check(f'{tag}: matched on a probe after the soft mark, no final submit',
          len(calls) == 5 and calls[-1][0] >= 3 and not any(c[1] for c in calls), calls)
    page.screenshot(path=str(OUT / f'{tag}-late-match.png'), full_page=True)
    # Cancel mid-probe: an in-flight answer must not repaint a closed dialog.
    state['mode'] = 'lag'; page.keyboard.press('Escape'); page.wait_for_timeout(200)
    start(); page.wait_for_timeout(1300); page.keyboard.press('Escape'); n = len(calls); page.wait_for_timeout(2500)
    check(f'{tag}: cancel stops probing', len(calls) == n and not page.locator('#ridewrap.on').count(), calls)
    ctx.close()


with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    run(b, {'width': 390, 'height': 844}, True, 'phone')
    run(b, {'width': 1280, 'height': 800}, False, 'desktop')
    b.close()
print(f'shot_ride_probe: {passed}/{passed + failed}')
sys.exit(1 if failed else 0)
