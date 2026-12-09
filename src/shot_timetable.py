#!/usr/bin/env python3
"""Gate: timetable pages are readable on a phone, and the map menu links them.

Phone width (390 px, DPR 3), both map skins (pixel default + plain). Asserts:
  - a rail timetable page (the widest grid: Eastern/Western, 27 stations)
    does not overflow the PAGE sideways; the grid scrolls inside its own
    wrapper instead, with the header row sticky;
  - the page states the times are scheduled, not real-time;
  - the map's menu has a Timetables item that is a real link to /timetables,
    at least 44 px tall and visible, in both skins.
The timetable page itself is server-rendered HTML with no skin, so it is shot
once; the menu is shot per skin. Screenshots go to output/.

Run (needs a local server, e.g. LIVE_FEED=off PORT=8755 python src/server.py):
  PLAYWRIGHT_BROWSERS_PATH=/opt/data/.pw .venv/bin/python src/shot_timetable.py [BASE]
"""
import json
import pathlib
import sys

from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8755"
OUT = pathlib.Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)
PAGE = "/line/eastern-western/timetable/manukau-to-swanson/mon-thu"
FAILS = []


def check(ok, msg):
    print(("PASS " if ok else "FAIL ") + msg)
    if not ok:
        FAILS.append(msg)


def phone(br, skin):
    ctx = br.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=3,
                         has_touch=True, is_mobile=True)
    ctx.add_init_script("try { localStorage.setItem('pixelSkin', %s); } catch (e) {}"
                        % json.dumps("1" if skin == "pixel" else "0"))
    return ctx


def timetable_page(br):
    ctx = phone(br, "pixel")
    pg = ctx.new_page()
    r = pg.goto(BASE + PAGE, wait_until="load")
    check(r is not None and r.status == 200, f"{PAGE} answers 200")
    m = pg.evaluate("""() => {
        const w = document.querySelector('.ttwrap');
        const th = document.querySelector('table.tt thead th');
        return {doc: document.documentElement.scrollWidth, vw: innerWidth,
                wrapScroll: w ? w.scrollWidth : 0, wrapClient: w ? w.clientWidth : 0,
                rows: document.querySelectorAll('table.tt tbody tr').length,
                sticky: th ? getComputedStyle(th).position : '',
                text: document.body.innerText};
    }""")
    check(m["doc"] <= m["vw"], f"page does not overflow sideways ({m['doc']} <= {m['vw']})")
    check(m["wrapScroll"] > m["wrapClient"] > 0,
          f"grid scrolls inside its wrapper ({m['wrapScroll']} > {m['wrapClient']})")
    check(m["rows"] > 40, f"grid has a full day of trains ({m['rows']} rows)")
    check(m["sticky"] == "sticky", "header row is sticky")
    check("Scheduled times only, not real-time" in m["text"], "labelled scheduled, not real-time")
    check("may be out of date" not in m["text"], "not stale with the current build")
    pg.screenshot(path=str(OUT / "timetable_phone.png"))
    # Scrolled sideways, to show the grid moves inside its box.
    pg.evaluate("document.querySelector('.ttwrap').scrollLeft = 400")
    pg.locator(".ttwrap").screenshot(path=str(OUT / "timetable_phone_grid_scrolled.png"))
    ctx.close()


def menu(br, skin):
    ctx = phone(br, skin)
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE + "/", wait_until="load")
    pg.wait_for_timeout(800)
    check(pg.evaluate("document.body.classList.contains('pixel')") == (skin == "pixel"),
          f"{skin}: skin applied")
    pg.click("#menubtn")
    pg.wait_for_timeout(300)
    box = pg.locator("#ttlink").bounding_box()
    check(box is not None and box["height"] >= 44, f"{skin}: Timetables item >= 44px tall ({box})")
    check(pg.locator("#ttlink").is_visible(), f"{skin}: Timetables item visible")
    check(pg.get_attribute("#ttlink", "href") == "/timetables", f"{skin}: links /timetables")
    check(not errs, f"{skin}: no page errors {errs}")
    pg.screenshot(path=str(OUT / f"timetable_menu_{skin}.png"))
    pg.click("#ttlink")
    pg.wait_for_load_state("load")
    check(pg.url.endswith("/timetables"), f"{skin}: menu item navigates to /timetables")
    ctx.close()


def main():
    with sync_playwright() as p:
        br = p.chromium.launch()
        timetable_page(br)
        for skin in ("pixel", "default"):
            menu(br, skin)
        br.close()
    print(f"\n{len(FAILS)} failure(s)")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
