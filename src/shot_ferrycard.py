#!/usr/bin/env python3
"""Gate: permanent ferry terminal names + the ferry card (mirrors the train card).

Asserted, phone + desktop x pixel + default skin:
  labels
    - ferries ON: `.stname.ferryname` labels exist and some are visible at the
      page's default zoom; "Devonport" is visible at zoom 14;
    - labels are pointer-events:none and a tap ON the label lands on the
      map (elementFromPoint is not the label) and hitsAt() opens the board;
    - rail station labels visible with ferries on == with ferries off
      (declutter ranks ferry names after every rail label);
    - ferries OFF: no ferry label in the DOM at all.
  card
    - full payload: every enriched field shows (title = terminus, vessel tag,
      route line, origin -> terminus, next stop + left, arrives + pier +
      late, speed, occupancy, fix age), no "(timetable)", no buttons;
    - timetable payload: "(timetable)" shown, no late/early/on-time;
    - sparse payload: none of those lines, no "?" placeholders;
    - HTML-ish vessel/dest render as text.

Fixture-driven (/api/trains route-mocked). SABOTAGE=1 serves index.html with
three deliberate regressions (labels take pointer events, vessel tag not
escaped, labels not permanent) and must FAIL; SABOTAGE=pe applies only the
pointer-events regression (otherwise masked by the missing labels).

Run (needs a local server, e.g. LIVE_FEED=off PORT=8761 python src/server.py):
  PLAYWRIGHT_BROWSERS_PATH=/opt/data/.pw .venv/bin/python src/shot_ferrycard.py [BASE]
"""
import json
import os
import pathlib
import sys

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8761"
SABOTAGE = os.environ.get("SABOTAGE") or ""
OUT = pathlib.Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/data/.pw")
from playwright.sync_api import sync_playwright  # noqa: E402

FAILS, PASSES = [], []


def check(ok, label):
    (PASSES if ok else FAILS).append(label)
    print(("  ok   " if ok else "  FAIL ") + label)


DEVONPORT = (-36.83317, 174.7954)
CITY = (-36.840, 174.775)   # Britomart / Downtown terminal / Devonport
# Open water, each > 1 km from every terminal and station: at zoom 14 a tap
# on one ferry is a single hit.
P_FULL = (-36.815, 174.83)
P_TT = (-36.805, 174.87)
P_SPARSE = (-36.86, 174.85)
P_HTML = (-36.79, 174.90)

FULL = {"id": "f-full", "vessel": "Kea", "route": "DEV",
        "dest": "Devonport Wharf", "colour": "#2a8cc8", "bearing": 90,
        "lat": P_FULL[0], "lon": P_FULL[1], "fix_age_s": 4,
        "origin": "Ferry Terminal - Downtown",
        "terminus": "Ferry Terminal - Devonport",
        "from": "Ferry Terminal - Downtown",
        "next_stop": "Ferry Terminal - Devonport", "pier": "2",
        "eta_s": 240, "eta_live": True, "delay_s": 180,
        "speed_kmh": 31.5, "occupancy": 1}
TT = {"id": "f-tt", "vessel": "Tiri", "route": "MTIA", "dest": "Matiatia",
      "colour": "#2a8cc8", "bearing": 45, "lat": P_TT[0], "lon": P_TT[1],
      "fix_age_s": 9, "origin": "Ferry Terminal - Downtown",
      "terminus": "Ferry Terminal - Waiheke",
      "next_stop": "Ferry Terminal - Waiheke", "eta_s": 1500,
      "eta_live": False}
SPARSE = {"id": "f-sparse", "vessel": "Lone", "dest": "Somewhere",
          "colour": "#2a8cc8", "bearing": 0,
          "lat": P_SPARSE[0], "lon": P_SPARSE[1]}
HTMLV = "Kea <i>&</i> Co"
HTMLD = "<b>Dev</b> & co"
HTMLF = {"id": "f-html", "vessel": HTMLV, "route": "<u>X</u>", "dest": HTMLD,
         "colour": "#2a8cc8", "bearing": 0, "lat": P_HTML[0],
         "lon": P_HTML[1], "fix_age_s": 3}
FIXTURE = {"count": 0, "in_service": 0, "out_of_service": 0, "trains": [],
           "services": [], "age_s": 5, "source": "gtfs-realtime",
           "error": None, "ferries": [FULL, TT, SPARSE, HTMLF]}


def point(pg, ll, dx=0, dy=0):
    return pg.evaluate(
        """([lat, lon, dx, dy]) => {
             const r = document.getElementById('map').getBoundingClientRect();
             const p = map.latLngToContainerPoint([lat, lon]);
             return [r.x + p.x + dx, r.y + p.y + dy]; }""",
        [ll[0], ll[1], dx, dy])


def tap(pg, device, xy):
    if device == "phone":
        pg.touchscreen.tap(xy[0], xy[1])
    else:
        pg.mouse.click(xy[0], xy[1])
    pg.wait_for_timeout(400)


def reset(pg, centre, zoom=14):
    pg.evaluate(
        """([lat, lon, z]) => {
             closeChooser();
             if (document.getElementById('stwrap').classList.contains('on'))
               closeBoard();
             map.closePopup();
             map.setView([lat, lon], z, {animate: false}); }""",
        [centre[0], centre[1], zoom])
    pg.wait_for_timeout(350)


VISIBLE_LABELS = """(sel) => {
  const r = document.getElementById('map').getBoundingClientRect();
  return [...document.querySelectorAll(sel)].filter(e => {
    const b = e.getBoundingClientRect(), cs = getComputedStyle(e);
    return cs.display !== 'none' && cs.visibility !== 'hidden'
      && +cs.opacity > 0 && !e.classList.contains('hidelabel')
      && b.width > 0 && b.right > r.left && b.left < r.right
      && b.bottom > r.top && b.top < r.bottom;
  }).map(e => e.innerText.trim()); }"""


def popup(pg):
    return pg.evaluate(
        """() => { const c = document.querySelector('.leaflet-popup-content');
                   return c ? {text: c.innerText.replace(/\\s+/g, ' ').trim(),
                               html: c.innerHTML,
                               buttons: c.querySelectorAll('button').length}
                            : null; }""")


def new_page(br, device, skin, ferries_on):
    w, h, dpr = (390, 844, 3) if device == "phone" else (1280, 900, 1)
    ctx = br.new_context(viewport={"width": w, "height": h},
                         device_scale_factor=dpr,
                         has_touch=(device == "phone"),
                         is_mobile=(device == "phone"))
    ctx.add_init_script(
        "try { localStorage.setItem('pixelSkin', %s);"
        " localStorage.setItem('showFerries', %s); } catch (e) {}"
        % (json.dumps("1" if skin == "pixel" else "0"),
           json.dumps("1" if ferries_on else "0")))
    ctx.route("**/api/trains*", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps(FIXTURE)))
    if SABOTAGE:
        def sab(route):
            resp = route.fetch()
            body = resp.text()
            body = body.replace(".stname { pointer-events:none;",
                                ".stname { pointer-events:auto;")
            if SABOTAGE != "pe":
                body = body.replace(
                    "<span class=\"unit\">${esc(f.vessel || 'Ferry')}</span>",
                    "<span class=\"unit\">${f.vessel || 'Ferry'}</span>")
                body = body.replace("bindTooltip(esc(ferryShort(t.name)), { permanent: true,",
                                    "bindTooltip(esc(ferryShort(t.name)), { permanent: false,")
            route.fulfill(response=resp, body=body)
        ctx.route(lambda u: u.rstrip("/") == BASE.rstrip("/")
                  or u.endswith("/index.html"), sab)
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE, wait_until="load", timeout=60000)
    pg.wait_for_function("STATION_PTS.length > 0", timeout=20000)
    pg.wait_for_function("ferryMarkers.size === 4", timeout=20000)
    if ferries_on:
        pg.wait_for_function("TERMINAL_PTS.length > 0", timeout=20000)
    pg.wait_for_timeout(800)
    return ctx, pg, errs


def run(br, device, skin):
    tag = f"{device}/{skin}"
    print(f"\n== {tag} ==")

    # ---- ferries OFF: no ferry names; record rail labels at default view
    ctx, pg, errs = new_page(br, device, skin, False)
    n_off = pg.evaluate("document.querySelectorAll('.stname.ferryname').length")
    rail_off = pg.evaluate(VISIBLE_LABELS, ".stname:not(.ferryname)")
    reset(pg, CITY, 13)
    rail_off13 = pg.evaluate(VISIBLE_LABELS, ".stname:not(.ferryname)")
    check(n_off == 0, f"{tag}: ferries off -> no ferry terminal labels ({n_off})")
    check(len(rail_off13) > 0,
          f"{tag}: rail labels visible at zoom 13 downtown ({len(rail_off13)})")
    check(not errs, f"{tag}: ferries off, no page errors {errs[:2]}")
    ctx.close()

    # ---- ferries ON
    ctx, pg, errs = new_page(br, device, skin, True)
    z0 = pg.evaluate("map.getZoom()")
    names = pg.evaluate("[...document.querySelectorAll('.stname.ferryname')].map(e => e.innerText.trim())")
    vis = pg.evaluate(VISIBLE_LABELS, ".stname.ferryname")
    rail_on = pg.evaluate(VISIBLE_LABELS, ".stname:not(.ferryname)")
    print(f"    default zoom {z0}; ferry labels visible: {vis}")
    check(len(names) > 5, f"{tag}: ferry terminal labels in the DOM ({len(names)})")
    check(len(vis) >= 1, f"{tag}: ferry labels visible at default zoom {z0} ({len(vis)})")
    check(not any("Ferry Terminal" in n for n in names),
          f"{tag}: names shortened ('Ferry Terminal' noise stripped)")
    check(sorted(rail_on) == sorted(rail_off),
          f"{tag}: rail labels identical with ferries on vs off "
          f"({len(rail_on)} vs {len(rail_off)})")
    reset(pg, CITY, 13)
    rail_on13 = pg.evaluate(VISIBLE_LABELS, ".stname:not(.ferryname)")
    vis13 = pg.evaluate(VISIBLE_LABELS, ".stname.ferryname")
    print(f"    zoom 13 downtown: rail {len(rail_on13)}, ferry {vis13}")
    check(sorted(rail_on13) == sorted(rail_off13) and len(vis13) >= 1,
          f"{tag}: zoom 13 downtown: rail labels identical on vs off "
          f"({len(rail_on13)} vs {len(rail_off13)}), ferry names shown ({len(vis13)})")
    pe = pg.evaluate("[...new Set([...document.querySelectorAll('.stname.ferryname')]"
                     ".map(e => getComputedStyle(e).pointerEvents))]")
    check(pe == ["none"], f"{tag}: ferry labels pointer-events {pe}")

    # tap on the label itself still resolves via hitsAt -> Devonport board
    reset(pg, DEVONPORT)
    lab = pg.evaluate("""() => { const e = [...document.querySelectorAll('.stname.ferryname')]
        .find(e => e.innerText.trim() === 'Devonport');
        if (!e) return null; const b = e.getBoundingClientRect();
        const cs = getComputedStyle(e);
        // Inside the label box, at its edge nearest the dot (the label sits
        // above the dot): a finger on the name, within hitsAt's 20 px pad.
        return {x: b.x + b.width / 2, y: b.bottom - 2,
                shown: cs.display !== 'none' && !e.classList.contains('hidelabel')}; }""")
    check(bool(lab and lab["shown"]), f"{tag}: 'Devonport' label shown at zoom 14")
    if lab:
        top = pg.evaluate("([x, y]) => { const e = document.elementFromPoint(x, y);"
                          " return e ? (e.className.baseVal ?? e.className) : ''; }",
                          [lab["x"], lab["y"]])
        check("ferryname" not in str(top),
              f"{tag}: label does not intercept the tap (hit: {str(top)[:40]})")
        tap(pg, device, (lab["x"], lab["y"]))
        s = pg.evaluate("({b: document.getElementById('stwrap').classList.contains('on'),"
                        " n: BOARD, k: BOARD_KIND})")
        check(s["b"] and s["k"] == "ferry" and s["n"] == "Ferry Terminal - Devonport",
              f"{tag}: tap on label opens Devonport ferry board via hitsAt ({s})")
    else:
        check(False, f"{tag}: label does not intercept the tap (no label)")
        check(False, f"{tag}: tap on label opens board (no label)")

    # ---- card: full payload
    reset(pg, P_FULL)
    tap(pg, device, point(pg, P_FULL))
    c = popup(pg)
    t = c["text"] if c else ""
    print(f"    full card: {t}")
    want = ["Devonport", "Kea", "Ferry route DEV", "Downtown → Devonport",
            "next stop Devonport", "(left Downtown)", "arrives 4m",
            "pier 2", "3 min late", "31.5 km/h", "Many seats", "fix 4s ago"]
    missing = [w for w in want if w not in t]
    check(bool(c) and t.startswith("Devonport Kea") and not missing,
          f"{tag}: full card shows every enriched field (missing {missing})")
    check(bool(c) and "(timetable)" not in t and "?" not in t,
          f"{tag}: full card has no timetable marker / placeholders")
    check(bool(c) and c["buttons"] == 0, f"{tag}: ferry card has no buttons")
    check(bool(c) and 'class="pop ferrypop"' in c["html"] and 'class="unit"' in c["html"],
          f"{tag}: card uses the train card classes (.pop, .unit tag)")
    if device == "phone" and skin == "pixel":
        pg.screenshot(path=str(OUT / "ferrycard_phone_full.png"))

    # ---- card: timetable-only ETA
    reset(pg, P_TT)
    tap(pg, device, point(pg, P_TT))
    c = popup(pg)
    t = c["text"] if c else ""
    print(f"    timetable card: {t}")
    check(bool(c) and "arrives 25m" in t and "(timetable)" in t
          and not any(w in t for w in ("late", "early", "on time", "left")),
          f"{tag}: timetable ETA marked, no delay claim")
    check(bool(c) and t.startswith("Waiheke Tiri") and "Downtown → Waiheke" in t,
          f"{tag}: timetable card title/origin->terminus")

    # ---- card: sparse
    reset(pg, P_SPARSE)
    tap(pg, device, point(pg, P_SPARSE))
    c = popup(pg)
    t = c["text"] if c else ""
    print(f"    sparse card: {t}")
    bad = [w for w in ("→", "next stop", "arrives", "arrived", "km/h", "pier",
                       "late", "early", "on time", "?", "Ferry route",
                       "undefined", "null", "NaN") if w in t]
    check(bool(c) and t.startswith("Somewhere Lone") and "fix time unknown" in t
          and "live position" not in t
          and not bad, f"{tag}: sparse card omits absent lines (bad {bad})")

    # ---- card: HTML-ish names
    reset(pg, P_HTML)
    tap(pg, device, point(pg, P_HTML))
    c = popup(pg)
    t = c["text"] if c else ""
    h = c["html"] if c else ""
    check(bool(c) and HTMLV in t and HTMLD in t and "<u>X</u>" in t,
          f"{tag}: HTML-ish vessel/dest/route render as text")
    check(bool(c) and "<i>" not in h and "<u>" not in h and "<b>Dev" not in h,
          f"{tag}: no injected markup in card HTML")
    check(not errs, f"{tag}: ferries on, no page errors {errs[:2]}")

    # phone screenshot: card + terminal labels
    if device == "phone" and skin == "pixel":
        reset(pg, (-36.832, 174.79), 13)
        pg.evaluate("void ferryMarkers.get('f-full').setLatLng([-36.836, 174.783])")
        pg.wait_for_timeout(200)
        pg.evaluate("void ferryMarkers.get('f-full').openPopup()")
        pg.wait_for_timeout(500)
        pg.screenshot(path=str(OUT / "ferrycard_phone.png"))
    ctx.close()


with sync_playwright() as p:
    br = p.chromium.launch()
    for device in ("phone", "desktop"):
        for skin in ("pixel", "default"):
            run(br, device, skin)
    br.close()

print(f"\n{len(PASSES)}/{len(PASSES) + len(FAILS)} passed" + (" (SABOTAGE)" if SABOTAGE else ""))
sys.exit(1 if FAILS else 0)
