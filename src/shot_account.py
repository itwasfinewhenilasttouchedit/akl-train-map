#!/usr/bin/env python3
"""Browser gate for the Account dialog and GPS ride flow."""
import json, re, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8755'
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else 'output')
OUT.mkdir(parents=True, exist_ok=True)
passed = failed = 0

def check(name, value, detail=''):
    global passed, failed
    ok = bool(value)
    print(('PASS ' if ok else 'FAIL ') + name + ((' — ' + detail) if detail else ''))
    passed += ok
    failed += not ok

def geo_script():
    return """
    (() => { const mode = new URLSearchParams(location.search).get('geo') || 'normal';
      let next = 0, timers = new Map(), seq = 0;
      navigator.geolocation.watchPosition = (ok, err) => { const id = ++seq;
        const timer = setInterval(() => { next++; if (mode === 'stall' && next > 2) return;
          if (mode === 'timeout' && next === 3 && err) err({code:3});
          ok({coords:{latitude:-36.85 + next*0.000225, longitude:174.76,
            accuracy:10, speed:null, heading:null}, timestamp:Date.now()});
        }, 100); timers.set(id, timer); return id;
      };
      navigator.geolocation.clearWatch = id => { clearInterval(timers.get(id)); timers.delete(id); };
    })();
    """

def main():
  global passed, failed
  with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    for viewport, mobile in [({'width':390,'height':844}, True), ({'width':1280,'height':800}, False)]:
      ctx = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
      page = ctx.new_page(); page.add_init_script("window.__RIDE_MIN_S=2;"); page.add_init_script(geo_script())
      errors=[]
      page.on('dialog', lambda d: (errors.append('dialog'), d.dismiss()))
      page.on('pageerror', lambda e: errors.append('pageerror:'+str(e)))
      page.on('console', lambda m: errors.append('console:'+m.text) if m.type == 'error' else None)
      state={'authenticated':False,'username':None,'needs_username':False,'rides':0,'rank':None}
      ride_log=[]; fleet_units=[{'set_no':101,'unit':'AMP 101','live':False}]
      ride_mode='coupled'; bodies=[]
      def api(route):
        nonlocal ride_mode
        u=route.request.url; body=route.request.post_data or ''
        if u.endswith('/api/auth/me'): route.fulfill(json=state)
        elif u.endswith('/api/auth/rides'): route.fulfill(json={'authenticated':bool(state['authenticated']),'rides':ride_log})
        elif u.endswith('/api/auth/request'): route.fulfill(json={'message':'Check your email — the link works once and expires in 15 minutes.'})
        elif u.endswith('/api/auth/username'):
          bodies.append(json.loads(body))
          if 'bad' in body: route.fulfill(json={'error':'That name is not available.'})
          else: state.update(authenticated=True, username='@rider', needs_username=False, rank=4); route.fulfill(json={'ok':True})
        elif u.endswith('/api/ride/verify'):
          samples=json.loads(body)['samples']; bodies.append({'samples':len(samples)})
          if ride_mode == 'error': route.fulfill(json={'ok':False,'message':'No train was close enough'})
          elif ride_mode == 'single': route.fulfill(json={'ok':True,'token':'tok','candidates':[{'set_no':116,'unit_label':'AMP 116','destination':'Swanson','coupled_with':[]}]})
          else: route.fulfill(json={'ok':True,'token':'tok','candidates':[{'set_no':390,'unit_label':'AMP 390','destination':'Swanson','coupled_with':[1046]},{'set_no':1046,'unit_label':'AMP 1046','destination':'Swanson','coupled_with':[390]}]})
        elif u.endswith('/api/ride/confirm'):
          bodies.append(json.loads(body)); state['rides'] += 1; route.fulfill(json={'ok':True,'already_ridden':False,'rides':state['rides']})
        elif u.endswith('/api/fleet/progress'): route.fulfill(json={'authenticated':bool(state['authenticated']),'set_nos':[]})
        elif u.endswith('/api/fleet/leaderboard'): route.fulfill(json={'entries':[]})
        elif u.endswith('/api/fleet/101'): route.fulfill(json={'set_no':101,'unit':'AMP 101','live':None,'archive':{'enabled':False},'reports':[]})
        elif u.endswith('/api/fleet'): route.fulfill(json={'units':fleet_units,'live_count':0,'archive':False})
        else: route.continue_()
      page.route('**/api/**', api)
      def open_account():
        page.click('#menubtn'); page.click('#accountbtn'); page.wait_for_timeout(80)
      page.goto(BASE+'/?test=1'); page.wait_for_timeout(300)
      open_account(); page.screenshot(path=str(OUT/'account-signedout.png'), full_page=True)
      check('signed-out account opens and focuses email', page.locator('#acemail').count()==1 and page.locator('#acemail').evaluate('(e)=>e===document.activeElement'))
      page.fill('#acemail','rider@example.com'); page.click('#acsend'); page.wait_for_timeout(80)
      check('confirmation states 15 minutes', '15 minutes' in page.locator('#acstatus').inner_text())
      page.keyboard.press('Escape'); state.update(authenticated=True,needs_username=True,username=None); page.reload(); page.wait_for_timeout(300); open_account()
      page.screenshot(path=str(OUT/'account-username.png'), full_page=True)
      page.fill('#acname','bad'); page.click('#acsave'); page.wait_for_timeout(80); check('server username error shown', 'That name is not available.' in page.locator('#acerr').inner_text())
      page.fill('#acname','@rider'); page.click('#acsave'); page.wait_for_timeout(150)
      check('leading @ stripped before username request', bodies[-1].get('username') == 'rider')
      # The trainer card shows rank in its own labelled row ("RANK  #4"), not as the old "rank #4" kicker.
      check('signed-in view shows name rides rank', '@rider' in page.locator('#accountbody').inner_text() and '#4' in page.locator('.tc-row', has_text='Rank').inner_text())
      check('signed-in Fleet hides account link', page.locator('#flaccountlink').is_visible() is False)
      check('first ride badge is locked at zero rides', 'locked' in page.locator('.account-badges .badge').first.get_attribute('class'))
      check('empty ride log state is shown', "No verified rides yet" in page.locator('#acrides').inner_text())
      # Regression: both leaderboard entry points must work, and closing the
      # leaderboard must leave the menu navigation usable.
      page.keyboard.press('Escape'); page.click('#menubtn'); page.click('#leaderboardbtn'); page.wait_for_timeout(100)
      check('menu Leaderboard opens leaderboard', page.locator('#leaderboardwrap.on').count() == 1)
      if page.locator('#leaderboardwrap.on').count(): page.click('#leaderboardclose')
      page.wait_for_timeout(80)
      check('leaderboard close closes menu leaderboard', page.locator('#leaderboardwrap.on').count() == 0)
      page.evaluate("document.getElementById('leaderboardwrap').classList.remove('on')")
      page.click('#menubtn'); page.click('#accountbtn'); page.wait_for_selector('#accountwrap.on')
      page.click('#acleader'); page.wait_for_timeout(100)
      check('trainer card Leaderboard opens leaderboard', page.locator('#leaderboardwrap.on').count() == 1)
      page.click('#leaderboardclose'); page.wait_for_timeout(80)
      check('leaderboard close closes trainer leaderboard', page.locator('#leaderboardwrap.on').count() == 0)
      page.evaluate("document.getElementById('leaderboardwrap').classList.remove('on')")
      page.click('#menubtn'); page.click('#fleetbtn'); page.wait_for_timeout(100)
      check('Fleet opens after trainer leaderboard close', page.locator('#flwrap.on').count() == 1)
      page.click('#flclose'); page.wait_for_timeout(80)
      page.wait_for_function("() => /^of \\d+ sets ridden$/.test(document.querySelector('#acridden')?.textContent || '')", timeout=5000)
      check('fleet total is labeled on ridden stat', re.fullmatch(r'of \d+ sets ridden', page.locator('#acridden').inner_text()) is not None)
      ride_log=[{'set_no':390,'created_at':int(__import__('time').time())-3600}]
      page.evaluate('accountView()'); page.wait_for_timeout(100)
      check('recent ride log renders set link', page.locator('#acrides .setlink').inner_text() == 'AM 390')
      ride_log=[]; page.evaluate('accountView()'); page.wait_for_timeout(100)
      check('ride log empty state renders after refresh', 'No verified rides yet' in page.locator('#acrides').inner_text())
      page.screenshot(path=str(OUT/'account-signedin.png')); check('menu label becomes @rider', page.locator('#accountbtn').inner_text() == '@rider')
      # Regression: Fleet -> set card -> Back must preserve the list, and the
      # Account entry must still reopen the authenticated trainer card.
      page.keyboard.press('Escape'); page.click('#menubtn'); page.click('#fleetbtn'); page.wait_for_selector('#flwrap.on'); page.wait_for_selector('#fllist .flrow');
      page.click('#fllist .flrow[data-set="101"]'); page.wait_for_selector('#fuwrap.on'); check('Fleet row opens set card', '101' in page.locator('#futitle').inner_text())
      page.click('#fuclose'); page.wait_for_timeout(80); check('set card Back returns to Fleet', page.locator('#flwrap.on').count() == 1 and page.locator('#fuwrap.on').count() == 0)
      page.click('#flclose'); page.click('#menubtn'); page.click('#accountbtn'); page.wait_for_selector('#accountwrap.on'); check('Account reopens trainer card after Fleet navigation', page.locator('.trainer-card').count() == 1)
      # coupled candidates
      page.click('#acride'); page.click('#ridstart'); page.wait_for_timeout(2400); page.screenshot(path=str(OUT/'ride-candidates.png'), full_page=True)
      check('coupled candidate wording', 'Which set are you in?' in page.locator('#ridebody').inner_text())
      page.click('button[data-set="1046"]'); page.wait_for_timeout(100); check('coupled confirmation sends set 1046', any(x.get('set_no') == '1046' for x in bodies if isinstance(x,dict)))
      check('ride recorded', 'Ride recorded' in page.locator('#ridebody').inner_text()); check('first ride badge is earned after ride', 'earned' in page.locator('.account-badges .badge').first.get_attribute('class')); page.screenshot(path=str(OUT/'ride-done.png'), full_page=True)
      page.click('#ridclose'); page.click('#acride'); page.click('#ridstart'); page.wait_for_timeout(500); check('progress screenshot', page.locator('#ridprogress').count()==1); page.screenshot(path=str(OUT/'ride-progress.png'), full_page=True); page.keyboard.press('Escape'); check('escape closes ride and returns focus', not page.locator('#ridewrap.on').count() and page.locator('#acride').evaluate('(e)=>e===document.activeElement'))
      # single candidate and server rejection
      ride_mode='single'; page.click('#acride'); page.click('#ridstart'); page.wait_for_timeout(2200); check('single candidate still requires Confirm', page.locator('.ride-candidate').inner_text()=='Confirm' and "You're on AMP 116 to Swanson" in page.locator('#ridebody').inner_text()); page.keyboard.press('Escape')
      ride_mode='error'; page.click('#acride'); page.click('#ridstart'); page.wait_for_timeout(2200); check('server no-match error and retry', 'No train was close enough' in page.locator('#ridebody').inner_text() and page.locator('#ridretry').count()==1); page.screenshot(path=str(OUT/'ride-error.png'), full_page=True); page.keyboard.press('Escape'); page.keyboard.press('Escape'); check('escape closes account', not page.locator('#accountwrap.on').count())
      # timeout and stalled modes are separate reloads so the fake starts fresh.
      for mode, label in [('timeout','timeout GPS error continues'), ('stall','stalled fixes leave progress')]:
        page.goto(BASE+f'/?test=1&geo={mode}'); page.wait_for_timeout(250); open_account(); page.click('#acride'); page.click('#ridstart'); page.wait_for_timeout(2400); check(label, not page.locator('#ridprogress').count())
      check('no unexpected browser errors', not errors, '; '.join(errors))
      ctx.close()
    browser.close()
  print(f'{passed} passed, {failed} failed')
  return 1 if failed else 0
if __name__ == '__main__': raise SystemExit(main())
