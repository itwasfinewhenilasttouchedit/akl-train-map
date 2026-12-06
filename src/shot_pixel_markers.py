#!/usr/bin/env python3
"""Exercise pixel vehicle markers and live skin switching against a local server."""
import os
import sys
from playwright.sync_api import sync_playwright

base = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8755'
os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', '/opt/data/.pw')
with sync_playwright() as p:
    browser = p.chromium.launch(args=['--no-sandbox'])
    page = browser.new_page(viewport={'width': 390, 'height': 844}, device_scale_factor=2)
    page.goto(base, wait_until='domcontentloaded')
    page.wait_for_timeout(1500)
    results = page.evaluate('''() => {
      const tests = {};
      document.body.classList.add('pixel');
      const train = icon('#123456', 45, false, true, null, 6);
      const oos = icon('#123456', 90, true, true, null, 3);
      const ferry = ferryIcon('#2a8cc8', 45);
      tests['train uses crisp rectangles'] = train.options.html.includes('crispEdges') && train.options.html.includes('<rect');
      tests['six cars retain second glyph'] = train.options.html.includes('class="car2"');
      tests['heading is quarter turn'] = train.options.html.includes('rotate(90 12 12)');
      tests['oos is hollow and moving tick rotates'] = oos.options.html.includes('rotate(90 12 12)') && oos.options.html.includes('crispEdges');
      tests['ferry uses crisp rectangles and its colour'] = ferry.options.html.includes('crispEdges') && ferry.options.html.includes('#2a8cc8');
      tests['train hit area and anchor preserved'] = String(train.options.iconSize)==='40,40' && String(train.options.iconAnchor)==='20,20';
      tests['oos and ferry hit areas and anchors preserved'] = String(oos.options.iconSize)==='32,32' && String(oos.options.iconAnchor)==='12,12' && String(ferry.options.iconAnchor)==='16,16';
      renderFerries([{id:'pixel-test',lat:-36.84,lon:174.77,colour:'#2a8cc8',bearing:45}]);
      const m = ferryMarkers.get('pixel-test');
      const tm = L.marker([-36.84,174.77], {icon:train});
      tm._t = {colour:'#123456', bearing:45, in_service:true, moving:true};
      tm._cars = 6; markers.set('pixel-test', tm);
      document.getElementById('skinbtn').click();
      tests['existing train switches to smooth without reload'] = !tm.options.icon.options.html.includes('crispEdges');
      tests['existing ferry switches to smooth without reload'] = !m.options.icon.options.html.includes('crispEdges');
      document.getElementById('skinbtn').click();
      tests['existing train switches back without reload'] = tm.options.icon.options.html.includes('crispEdges');
      tests['existing ferry switches back without reload'] = m.options.icon.options.html.includes('crispEdges');
      document.body.classList.remove('pixel');
      tests['smooth train unchanged'] = icon('#123456',0,false,false,null,3).options.html.includes('M12 1.5 L20 21');
      tests['smooth ferry unchanged'] = ferryIcon('#123456',0).options.html.includes('M6 18h20');
      return tests;
    }''')
    for name, ok in results.items():
        print(('PASS ' if ok else 'FAIL ') + name)
    print(f'{sum(results.values())}/{len(results)} passed')
    browser.close()
    sys.exit(0 if all(results.values()) else 1)
