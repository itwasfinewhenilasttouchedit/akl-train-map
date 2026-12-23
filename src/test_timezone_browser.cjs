const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const cases = [
 ['winter_NZST','2027-07-15T19:50:00Z','08:00'],
 ['summer_NZDT','2027-01-15T18:50:00Z','08:00'],
 ['DST_start_September','2027-09-25T13:55:00Z','03:05'],
 ['DST_end_April','2027-04-03T13:55:00Z','02:05'],
 ['before_midnight_24h_stop','2027-07-15T11:50:00Z','00:00'],
 ['prior_service_after_midnight','2027-07-15T12:05:00Z','00:15'],
];
(async () => {
 const browser = await chromium.launch({headless:true, args:['--no-sandbox']});
 for (const [label, now, wall] of cases) {
  const context = await browser.newContext({timezoneId:'Pacific/Auckland'});
  const page = await context.newPage();
  await page.clock.install({time:new Date(now)});
  const errs=[]; page.on('pageerror', e=>errs.push(e.message));
  await page.route('**/*', async route => {
   const url=new URL(route.request().url());
   if (url.hostname !== '127.0.0.1') return route.abort();
   if (url.pathname.startsWith('/static/')) return route.continue({url:'http://127.0.0.1:18766/'+url.pathname.slice(8)});
   if (url.pathname === '/api/departures') return route.fulfill({json:{station:'Bravo',source:'timetable',live_error:'fixture',cancellations_checked:false,departures:[{dep:wall,dest:'Charlie',mins_away:10,trip_id:'fixture'}]}});
   if (url.pathname === '/api/trains') return route.fulfill({json:{ts:Math.floor(Date.parse(now)/1000),count:1,in_service:1,out_of_service:0,trains:[{trip_id:'fixture',unit:'AMP 701',route:'S-C-201',line:'Southern',dest:'Charlie',to:'Bravo',lat:-36.85,lon:174.77,bearing:0,in_service:true,moving:true,eta_s:600,colour:'#ff0000'}]}});
   if (url.pathname.startsWith('/api/')) return route.fulfill({json:{}});
   return route.continue();
  });
  try {
   await page.goto('http://127.0.0.1:18766/',{waitUntil:'domcontentloaded', timeout:30000});
   await page.waitForFunction('typeof openBoard === "function" && typeof popupFor === "function"');
   await page.evaluate(() => openBoard('Bravo'));
   await page.waitForSelector('#stres .brow .btime');
   const board = await page.locator('#stres .brow .btime').innerText();
   await page.waitForFunction('markers.size > 0');
   await page.evaluate(() => [...markers.values()][0].openPopup());
   const map = await page.locator('.leaflet-popup-content').innerText();
   assert.equal(board.trim(),wall);
   assert.match(map,/arrives 10m/);
   console.log(JSON.stringify({label,clock:await page.evaluate(()=>new Date().toISOString()),board:board.trim(),mapPopup:map.match(/arrives [^\n]*/)[0],pageErrors:errs}));
   assert.deepEqual(errs,[]);
  } finally { await context.close(); }
 }
 await browser.close();
})().catch(e=>{console.error(e);process.exitCode=1});
