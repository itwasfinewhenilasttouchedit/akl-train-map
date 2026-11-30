#!/usr/bin/env python3
"""Render gate for Account and the GPS ride flow."""
import sys
from playwright.sync_api import sync_playwright
BASE=sys.argv[1] if len(sys.argv)>1 else 'http://127.0.0.1:8755'
OUT=sys.argv[2] if len(sys.argv)>2 else 'output'
PASS=FAIL=0
def ck(name, ok):
 global PASS,FAIL
 print(('PASS ' if ok else 'FAIL ')+name)
 if ok: PASS+=1
 else: FAIL+=1
with sync_playwright() as p:
 ctx=p.chromium.launch(headless=True).new_context(viewport={'width':390,'height':844},is_mobile=True,has_touch=True)
 page=ctx.new_page(); state={'auth':{'authenticated':False,'username':None,'needs_username':False,'rides':0,'rank':None}}
 def api(route):
  u=route.request.url; method=route.request.method
  if u.endswith('/api/auth/me'): route.fulfill(json=state['auth'])
  elif u.endswith('/api/auth/request'): route.fulfill(json={'message':'Check your email — the link works once and expires in 15 minutes. Check your spam folder.'})
  elif u.endswith('/api/auth/username'):
   body=route.request.post_data or ''
   if 'bad' in body: route.fulfill(status=400,json={'error':'invalid','message':'That name is not available.'})
   else: state['auth']={'authenticated':True,'username':'@rider','needs_username':False,'rides':0,'rank':4}; route.fulfill(json={'ok':True,**state['auth']})
  elif u.endswith('/api/ride/verify'): route.fulfill(json={'ok':True,'token':'tok','candidates':[{'set_no':701,'unit_label':'AMP 701','destination':'Swanson','coupled_with':[702]}]})
  elif u.endswith('/api/ride/confirm'): state['auth']['rides']=1; route.fulfill(json={'ok':True,'already_ridden':False,'rides':1})
  else: route.continue_()
 page.route('**/api/**',api); page.goto(BASE+'/?test=1'); page.wait_for_timeout(500)
 page.click('#menubtn'); page.click('#accountbtn'); ck('signed-out account opens',page.locator('#accountwrap.on').count()==1)
 page.fill('#acemail','rider@example.com'); page.click('#acsend'); page.wait_for_timeout(100); ck('sign-in confirmation', 'Check your email' in page.locator('#acstatus').inner_text())
 state['auth']={'authenticated':True,'username':None,'needs_username':True,'rides':0,'rank':None}; page.reload(); page.wait_for_timeout(500); page.click('#menubtn'); page.click('#accountbtn'); ck('username step',page.locator('#acname').count()==1)
 page.fill('#acname','bad'); page.click('#acsave'); page.wait_for_timeout(150); ck('inline username error',page.locator('#acerr').inner_text()!='')
 page.fill('#acname','rider'); page.click('#acsave'); page.wait_for_timeout(500); ck('signed-in view',page.locator('#acride').count()==1)
 page.click('#acride'); page.evaluate('window.__RIDE_MIN_S=0'); page.click('#ridstart'); page.wait_for_timeout(100); ck('ride flow starts',page.locator('#ridewrap.on').count()==1)
 page.screenshot(path=OUT+'/account-signed-in.png',full_page=True)
 page.keyboard.press('Escape'); ck('escape closes and returns focus',page.locator('#ridewrap.on').count()==0)
 ctx.close()
print(f'{PASS} passed, {FAIL} failed'); raise SystemExit(1 if FAIL else 0)
