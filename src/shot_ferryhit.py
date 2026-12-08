#!/usr/bin/env python3
"""Gate: ferries and ferry terminals obey the same tap rules as trains/stations.

The bug: the map's single capture-phase click handler asked hitsAt(), which
only knew rail stations and trains. A tap within 20 px of a rail station was
swallowed and opened the RAIL board even when the finger was on a ferry or on
the Downtown ferry terminal beside Waitematā; elsewhere a terminal was a 10 px
Leaflet dot with its own native click, far under a usable target.

Rules asserted (same as trains, see hitsAt() in web/index.html):
  - 20 px pad; ferry = its icon box (inside = distance 0), terminal = distance
    to the dot; only while the ferry layers are on the map;
  - exactly one hit selects it, two or more open the chooser; no precedence;
  - ferry layer OFF: a tap near Waitematā opens the rail board directly.

Fixture-driven: /api/trains is route-mocked with one ferry sitting between the
Downtown terminal and Waitematā station, and one isolated ferry mid-harbour.
Devonport terminal is the isolated terminal.

Run (needs a local server, e.g. LIVE_FEED=off PORT=8755 python src/server.py):
  PLAYWRIGHT_BROWSERS_PATH=/opt/data/.pw .venv/bin/python src/shot_ferryhit.py [BASE]
"""
import json
import os
import pathlib
import sys

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8755"
OUT = pathlib.Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/data/.pw")
from playwright.sync_api import sync_playwright  # noqa: E402

FAILS, PASSES = [], []


def check(ok, label):
    (PASSES if ok else FAILS).append(label)
    print(("  ok   " if ok else "  FAIL ") + label)


# Downtown ferry terminal (-36.84269, 174.76704) and Waitematā platform 1
# (-36.84431, 174.76869) are ~230 m apart: ~30 px at zoom 14. KEA sits at the
# midpoint, so a tap on it is within 20 px of both dots.
WAITEMATA = (-36.84431, 174.76869)
DOWNTOWN = (-36.84269, 174.76704)
DEVONPORT = (-36.83317, 174.7954)
MID = ((WAITEMATA[0] + DOWNTOWN[0]) / 2, (WAITEMATA[1] + DOWNTOWN[1]) / 2)
LONE = (-36.815, 174.83)   # open harbour, >2 km from any terminal/station

# The vessel name carries markup on purpose: the chooser must esc() it.
KEA = "Kea <i>&</i> Co"
FIXTURE = {
    "count": 0, "in_service": 0, "out_of_service": 0, "trains": [],
    "services": [], "age_s": 5, "source": "gtfs-realtime", "error": None,
    "ferries": [
        {"id": "f-kea", "vessel": KEA, "route": "Devonport",
         "dest": "Devonport", "colour": "#2a8cc8", "bearing": 90,
         "lat": MID[0], "lon": MID[1], "fix_age_s": 4},
        {"id": "f-lone", "vessel": "Lone Rider", "route": "Waiheke",
         "dest": "Matiatia", "colour": "#2a8cc8", "bearing": 45,
         "lat": LONE[0], "lon": LONE[1], "fix_age_s": 4},
    ],
}


def point(pg, ll, dx=0, dy=0):
    """Viewport coords of a latlng (+ pixel offset)."""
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
    pg.wait_for_timeout(300)


def state(pg):
    return pg.evaluate(
        """() => ({
             chooser: document.getElementById('pickwrap').classList.contains('on'),
             rows: [...document.querySelectorAll('#pickbody .pickrow')]
                     .map(b => b.innerText.replace(/\\s+/g, ' ').trim()),
             rowsHtml: document.getElementById('pickbody').innerHTML,
             board: document.getElementById('stwrap').classList.contains('on'),
             boardName: BOARD, boardKind: BOARD_KIND,
             popups: [...ferryMarkers.entries()]
                       .filter(([, m]) => m.isPopupOpen()).map(([id]) => id),
             trainPopup: [...markers.values()].some(m => m.isPopupOpen()),
           })""")


def run(br, device, skin, ferries_on):
    tag = f"{device}/{skin}/ferries-{'on' if ferries_on else 'off'}"
    print(f"\n== {tag} ==")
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
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE, wait_until="load", timeout=60000)
    pg.wait_for_function("STATION_PTS.length > 0", timeout=20000)
    pg.wait_for_function("ferryMarkers.size === 2", timeout=20000)
    if ferries_on:
        pg.wait_for_function("TERMINAL_PTS.length > 0", timeout=20000)
    pg.wait_for_timeout(500)
    check(pg.evaluate("document.body.classList.contains('pixel')")
          == (skin == "pixel"), f"{tag}: skin is {skin}")

    if not ferries_on:
        # Regression: ferry layer off -> rail behaviour unchanged.
        reset(pg, WAITEMATA)
        tap(pg, device, point(pg, WAITEMATA, 8, 6))
        s = state(pg)
        check(s["board"] and s["boardName"] == "Waitemata"
              and s["boardKind"] == "rail" and not s["chooser"],
              f"{tag}: tap near Waitematā opens the rail board directly "
              f"({s['boardName']}/{s['boardKind']}, chooser={s['chooser']})")
        reset(pg, MID)
        tap(pg, device, point(pg, MID))
        s = state(pg)
        check(not s["popups"] and not s["chooser"]
              and s["boardKind"] == "rail",
              f"{tag}: hidden ferry/terminal never enter the hit list")
        check(not errs, f"{tag}: no page errors {errs[:2]}")
        ctx.close()
        return

    # 1. isolated ferry -> its popup, nothing else
    reset(pg, LONE)
    tap(pg, device, point(pg, LONE))
    s = state(pg)
    check(s["popups"] == ["f-lone"] and not s["chooser"] and not s["board"],
          f"{tag}: tap on isolated ferry opens its popup ({s['popups']})")

    # 1b. icon box edge: 12 px off centre is still inside the 32 px box
    reset(pg, LONE)
    tap(pg, device, point(pg, LONE, 12, -12))
    s = state(pg)
    check(s["popups"] == ["f-lone"] and not s["chooser"],
          f"{tag}: tap 12 px off isolated ferry centre still opens it")

    # 2. isolated terminal: 15 px off the 10 px dot still opens the board
    reset(pg, DEVONPORT)
    tap(pg, device, point(pg, DEVONPORT, 12, 9))
    s = state(pg)
    check(s["board"] and s["boardKind"] == "ferry"
          and s["boardName"] == "Ferry Terminal - Devonport"
          and not s["chooser"],
          f"{tag}: tap 15 px from isolated terminal opens its ferry board "
          f"({s['boardName']}/{s['boardKind']})")

    # 2b. outside the pad (30 px away) nothing is selected
    reset(pg, DEVONPORT)
    tap(pg, device, point(pg, DEVONPORT, 30, 0))
    s = state(pg)
    check(not s["board"] and not s["chooser"] and not s["popups"],
          f"{tag}: tap 30 px from isolated terminal selects nothing")

    # 3. overlap: ferry + terminal + rail station -> chooser with all three
    reset(pg, MID)
    tap(pg, device, point(pg, MID))
    s = state(pg)
    rows = s["rows"]
    print("    chooser rows: " + " | ".join(rows))
    check(s["chooser"] and not s["board"] and not s["popups"],
          f"{tag}: overlap tap opens the chooser, selects nothing yet")
    check(len(rows) == 3, f"{tag}: chooser lists exactly 3 rows ({len(rows)})")
    kea_row = [r for r in rows if KEA in r]
    # Row = the ferry card's title (destination) + subtitle (vessel . route
    # line), see ferryTitle()/ferryRouteLine() in web/index.html.
    check(bool(kea_row) and kea_row[0].startswith("Devonport")
          and "Ferry route Devonport" in kea_row[0],
          f"{tag}: ferry row shows destination, vessel and route (card title/subtitle)")
    check("<i>" not in s["rowsHtml"] and "&lt;i&gt;" in s["rowsHtml"],
          f"{tag}: vessel name is escaped in the chooser")
    check(any("Ferry Terminal - Downtown" in r
              and "Ferry terminal · next departures" in r for r in rows),
          f"{tag}: terminal row present")
    check(any(r.startswith("Waitemata") and "Station · next departures" in r
              for r in rows), f"{tag}: rail station row present")
    pg.screenshot(path=str(OUT / f"ferryhit_{device}_{skin}.png"))

    # each row works
    for i, r in enumerate(rows):
        reset(pg, MID)
        tap(pg, device, point(pg, MID))
        pg.locator("#pickbody .pickrow").nth(i).click()
        pg.wait_for_timeout(400)
        s = state(pg)
        if KEA in r:
            ok = s["popups"] == ["f-kea"] and not s["board"]
        elif r.startswith("Ferry Terminal"):
            ok = (s["board"] and s["boardKind"] == "ferry"
                  and s["boardName"] == "Ferry Terminal - Downtown")
        else:
            ok = (s["board"] and s["boardKind"] == "rail"
                  and s["boardName"] == "Waitemata")
        check(ok and not s["chooser"],
              f"{tag}: chooser row {i} ({r[:28]}) selects its target "
              f"[{s['boardName']}/{s['boardKind']} popups={s['popups']}]")

    check(not errs, f"{tag}: no page errors {errs[:2]}")
    ctx.close()


with sync_playwright() as p:
    br = p.chromium.launch()
    for device in ("phone", "desktop"):
        for skin in ("pixel", "default"):
            run(br, device, skin, True)
            run(br, device, skin, False)
    br.close()

print(f"\n{len(PASSES)}/{len(PASSES) + len(FAILS)} passed")
sys.exit(1 if FAILS else 0)
