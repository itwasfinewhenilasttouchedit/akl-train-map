#!/usr/bin/env python3
"""Gate: a 6-car service warns about BOTH halves.

The bug this exists for: reports are keyed on the SET, but a rider boards a
SERVICE. AT names only one set against a trip, so AM 593 coupled to AM 851
showed a clean popup and a clean service panel while 851's severe smell report
sat on the other half of the train the rider was about to board. The station board flagged it
(it keys on the reported set) and the service panel did not — the map
contradicting itself on the same train.

Driven from a FIXTURE, not live data, because whether two reported sets happen
to be coupled right now is luck.

Run: PLAYWRIGHT_BROWSERS_PATH=/opt/data/.pw .venv/bin/python src/shot_couple.py [BASE]
"""
import os
import sys
import pathlib

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8755"
OUT = pathlib.Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/data/.pw")
from playwright.sync_api import sync_playwright  # noqa: E402

FAILS, PASSES = [], []


def check(ok, label):
    (PASSES if ok else FAILS).append(label)
    print(("  ok   " if ok else "  FAIL ") + label)


# AM 593 is the named, CLEAN set. AM 851 is its coupled partner and carries a
# severe smell report in car 2 — exactly the screenshot that started this.
FIXTURE = """
  BOARD = 'Baldwin Ave'; BOARD_SOURCE = 'at-live';
  FB['851'] = {n:1, n_neg:1, worst:3, worst_neg:3, n_praise:0, n_people:0,
               top_category:'smell', top_category_label:'Smell',
               top_fault:'smell', top_fault_label:'Smell',
               worst_car:2, worst_car_label:'Car 2 of 3', worst_car_n:1,
               cars:{'2':1}};
  delete FB['593'];
  COUPLES['593'] = {partner:'851', consist:6, position:'front', cars:[1,2,3],
                    source:'at', order_source:'inferred'};
  COUPLES['851'] = {partner:'593', consist:6, position:'rear', cars:[4,5,6],
                    source:'at', order_source:'inferred'};
  LAST_ALERTS = {now:[], upcoming:[]};
  BOARD_DEPS = [{dep:'08:06', dest:'Manukau', route:'E-W', platform:'1',
                 eta_s:120, live:true,
                 risk:{state:'no-data', set_no:593, unit:'AMP 593',
                       why:'no open smell reports for this train'}}];
"""


def run(pg, skin):
    print(f"\n== {skin} skin ==")
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.set_viewport_size({"width": 390, "height": 844})
    pg.goto(BASE, wait_until="domcontentloaded")
    pg.wait_for_timeout(2500)
    pg.evaluate("s => document.body.classList.toggle('pixel', s === 'pixel')", skin)
    pg.evaluate(FIXTURE)
    pg.wait_for_timeout(200)

    # --- report form: consist comes from the feed --------------------------
    pg.evaluate("openForm('AMP 593')")
    pg.wait_for_selector("#fbwrap.on", timeout=5000)
    check(pg.locator("#lenpick").count() == 0,
          "report form has no rider length picker")
    check(pg.locator("#carpick .car:not(.nosure)").count() == 6,
          "coupled 6-car prefill draws six carriages")
    pg.keyboard.press("Escape")
    pg.wait_for_timeout(200)

    # --- the service panel -------------------------------------------------
    pg.evaluate("openService(0)")
    pg.wait_for_selector("#svwrap.on", timeout=5000)
    pg.wait_for_timeout(300)
    body = pg.evaluate("document.getElementById('svbody').innerText").lower()
    print("    panel says: " + " / ".join(
        l for l in body.splitlines() if l.strip())[:300])

    check("851" in body, "service panel names the coupled set AM 851")
    check("pee train" in body or "open report" in body,
          "service panel states the partner's fault")
    check("no open reports for this train" not in body,
          "service panel does NOT claim the train is clean")
    check("6 carriages" in body,
          "service panel explains the six-car formation")
    check("walk between" not in body and "gangway" not in body,
          "service panel makes no walking or gangway claim")
    # The service panel must not imply passage between coupled units.
    # 593 is the front half, so the fault must be placed at the BACK and the
    # rider told where to sit — "AM 851 has a severe report" is depot talk.
    check("back 3 carriages" in body, "panel places the fault by carriage, not set")
    check("board the front half" in body, "panel says where to board")
    # The carriage number in the words must be the one shaded in the diagram.
    # Car 2 of the REAR set is absolute carriage 5; saying "car 2" beside a
    # diagram with carriage 5 shaded is the card contradicting itself.
    check("carriage 5" in body, "carriage number is absolute, matching the diagram")
    check("car 2 of the three" not in body and "car 2 of 3" not in body,
          "no per-set carriage numbering in the verdict")
    # Honesty: it must still be clear WHICH set was reported.
    check("851" in pg.evaluate("document.getElementById('svbody').innerText")
          or "851" in pg.evaluate("document.getElementById('svtitle').innerText"),
          "panel still identifies the sets as provenance")
    pg.screenshot(path=str(OUT / f"couple_service_{skin}.png"))
    pg.keyboard.press("Escape")
    pg.wait_for_timeout(200)

    # --- the map popup -----------------------------------------------------
    html = pg.evaluate("popupFor({unit:'AMP 593', dest:'Manukau', route:'E-W',"
                       " consist:6, partner_set:'851', consist_position:'front',"
                       " trip_id:'x', eta_s:120, platform:'1'})").lower()
    check("851" in html, "popup names the coupled set AM 851")
    check("back 3 carriages" in html,
          "popup places the fault by carriage, not by 'other half'")
    check("pee train" in html or "open report" in html,
          "popup states the partner's fault")
    check("walk between" not in html and "gangway" not in html,
          "popup makes no walking or gangway claim")
    # The detail history is a SERVICE history: both set queries are merged by
    # report id, while each row keeps its own set/car provenance.
    merged = pg.evaluate("mergeReports([[{id:1,set_no:593,occurred_at:'2026-01-01'},"
                         "{id:2,set_no:593,occurred_at:'2026-01-02'}],"
                         "[{id:2,set_no:593,occurred_at:'2026-01-02'},"
                         "{id:3,set_no:851,occurred_at:'2026-01-03'}]])")
    check(len(merged) == 3 and [r["id"] for r in merged] == [3, 2, 1],
          "multi-unit history merges both sets once in date order")
    check(pg.evaluate("reportSetNos('593')") == ["593", "851"],
          "rolling-set history queries every current set")
    check("history (1)" in html,
          "detail history count includes the partner set")

    # The map has one rendered marker at the lead half. Its warning input must
    # be service-scoped, or the clean lead would hide 851's triangle.
    marker = pg.evaluate("""() => {
      const f = markerFlag({unit:'AMP 593'});
      const i = icon('#08f', 0, false, true, f);
      return {n_neg:f && f.n_neg, cls:i.options.className, html:i.options.html};
    }""")
    check(marker["n_neg"] == 1 and "flagged" in marker["cls"],
          "single lead marker inherits the partner fault")
    check("M7 0.8" in marker["html"],
          "single lead marker renders the warning triangle")

    # --- the carriage diagram ---------------------------------------------
    diag = pg.evaluate("trainDiagram('AMP 593')")
    shaded = diag.count("bad lvl")
    check(shaded >= 1, f"diagram shades the partner's reported carriage ({shaded})")
    # Car 2 of the REAR half is absolute car 5.
    check('<span class="dnum">5</span>' in diag.replace("\n", " "),
          "the shaded carriage is the one actually reported")
    # The drawing is for standing on a platform, not for the depot: no set
    # numbers in its legend or its tooltips.
    check("AM 593" not in diag and "AM 851" not in diag,
          "diagram carries no set numbers")

    # --- the far half must not be dimmed ----------------------------------
    # `.dcar.other { opacity:.42 }` was a leftover of the old premise (the
    # partner was "not ours to judge"). It is one train now, and the dimming
    # faded the WARNING: rgba(213,41,35,.34) inside a .42 box composites to
    # ~.14 effective alpha, making the single carriage to avoid the faintest
    # thing in the drawing. Measured, because "looks fine" is how it shipped.
    #
    # insertAdjacentHTML is an XSS sink in general; it is safe here because
    # this is a TEST harness injecting trainDiagram()'s own output, which is
    # built from esc()'d values in web/index.html, against a fixture we wrote
    # two screens up. No user input reaches it. The probe is needed because
    # computed opacity and box geometry only exist once the markup is laid
    # out in a real document — reading the HTML string cannot catch a CSS
    # rule that fades a warning.
    pg.evaluate("""() => {
      document.getElementById('probe')?.remove();
      document.body.insertAdjacentHTML('beforeend',
        '<div id="probe" style="position:fixed;top:0;left:0;width:330px;'
        + 'z-index:99999;background:#161c24;padding:8px">'
        + trainDiagram('AMP 593') + '</div>');
    }""")
    pg.wait_for_timeout(200)
    cars = pg.evaluate("""() => [...document.querySelectorAll('#probe .dcar')]
      .map(d => { const s = getComputedStyle(d), r = d.getBoundingClientRect();
                  return {op: parseFloat(s.opacity), bg: s.backgroundColor,
                          x: r.x, w: r.width, cls: d.className}; })""")
    check(len(cars) == 6, f"six carriages drawn ({len(cars)})")
    faded = [i + 1 for i, c in enumerate(cars) if c["op"] < 0.999]
    check(not faded, f"no carriage is dimmed — decoration must not fade data ({faded})")
    # The reported carriage must be the MOST prominent, not the least.
    alphas = [float((c["bg"].split(",")[-1].strip(" )") or 1))
              if c["bg"].startswith("rgba") else 1.0 for c in cars]
    worst = max(range(len(cars)), key=lambda i: alphas[i] if "bad" in cars[i]["cls"] else -1)
    check("bad" in cars[worst]["cls"] and worst == 4,
          f"carriage 5 carries the strongest shading (got carriage {worst + 1})")
    # The join is still legible — by geometry now, not by fading.
    gaps = [round(cars[i + 1]["x"] - (cars[i]["x"] + cars[i]["w"]), 1)
            for i in range(5)]
    check(gaps[2] > gaps[0] + 3,
          f"a visible coupling gap separates the halves ({gaps})")
    pg.evaluate("document.getElementById('probe')?.remove()")

    # --- the inverse: a genuinely clean 6-car must stay clean --------------
    pg.evaluate("delete FB['851'];")
    pg.evaluate("openService(0)")
    pg.wait_for_timeout(300)
    clean = pg.evaluate("document.getElementById('svbody').innerText").lower()
    check("no open reports for this train" in clean,
          "a genuinely clean 6-car still reads as clean (no false alarm)")
    # The set numbers stay on the card as provenance, so their presence proves
    # nothing — what must NOT appear is a warning about the other half.
    check("pee train" not in clean and "open report" not in clean.replace(
              "no open reports for this train", ""),
          "clean case raises no warning about either half")
    pg.keyboard.press("Escape")

    check(not errs, f"zero JS errors ({errs[:2]})")


with sync_playwright() as p:
    b = p.chromium.launch()
    for skin in ("default", "pixel"):
        pg = b.new_page()
        run(pg, skin)
        pg.close()
    b.close()

print(f"\n{len(PASSES)} passed, {len(FAILS)} failed")
for f in FAILS:
    print("  FAILED: " + f)
sys.exit(1 if FAILS else 0)
