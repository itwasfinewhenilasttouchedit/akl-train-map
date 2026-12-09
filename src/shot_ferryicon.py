#!/usr/bin/env python3
"""Gate: ferry map icons are drawn at the right scale, centred and uncropped.

The bug (PR #47, 004b6e7): the pixel-skin ferry was drawn at TWO screen
pixels per art pixel inside the unchanged 32 px icon box. Measured render:
the boat was ~20x28 px against a ~12x11 px pixel train (pre-#47 ferry:
12x12), the bow pixel on diagonal headings touched/was cut by the SVG edge,
and the hull sat 1-1.5 px off the map anchor. (Pre-existing, default skin:
the smooth ferry's drawing sat 2 px below its rotation centre, so it swung
2-3.5 px around the vessel's position as the bearing changed.)

This suite measures what the browser actually painted, not the SVG source:
/api/trains is route-mocked with one ferry per compass point in open water,
a pixel/default train is placed beside them via icon(), the map tiles and
lanes are hidden behind a flat magenta backdrop, and each marker is
screenshotted. The opaque-pixel bounding box is then measured in CSS px
relative to the marker's map anchor.

Rules asserted per device (phone 390x844 @3x touch, desktop 1280x900 @1x)
and skin (pixel, default):
  - the ferry glyph is between 0.9x and 1.6x the train glyph on each axis
    (a boat may be a little bigger than a train; it may not double);
  - the ferry fits inside its icon box at every bearing (no cropped bow);
  - the glyph centre stays within 1.5 px of the anchor on cardinal
    headings (2.5 px on diagonals), so taps land on the drawing;
  - the icon box stays 32x32 with anchor 16,16 (the hitsAt() ferry box);
  - the 90/180/270 degree glyphs are the bow-up glyph turned about the
    anchor (pixel-exact on the pixel skin), and the bearing changes it.

Run (needs a local server, e.g. LIVE_FEED=off PORT=8755 python src/server.py):
  PLAYWRIGHT_BROWSERS_PATH=/opt/data/.pw .venv/bin/python src/shot_ferryicon.py [BASE] [OUTDIR]
Screenshots: OUTDIR/ferryicon_<device>_<skin>.png (zoomed contact sheet).
"""
import base64
import json
import os
import pathlib
import sys

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8755"
OUT = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else (
    pathlib.Path(__file__).resolve().parent.parent / "output")
OUT.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "/opt/data/.pw")
from playwright.sync_api import sync_playwright  # noqa: E402

FAILS, PASSES = [], []


def check(ok, label):
    (PASSES if ok else FAILS).append(label)
    print(("  ok   " if ok else "  FAIL ") + label)


# Open water in the Hauraki Gulf, well clear of terminals and stations.
CENTRE = (-36.80, 174.90)
BEARINGS = [0, 45, 90, 135, 180, 225, 270, 315]
COLOUR = "#2a8cc8"     # AT's ferry blue (every route)
TRAIN = "#123456"


def ferry_at(i):
    # 4 x 2 grid, ~90 px apart at zoom 14.
    col, row = i % 4, i // 4
    return (CENTRE[0] + 0.004 - row * 0.008, CENTRE[1] - 0.012 + col * 0.008)


FIXTURE = {
    "count": 0, "in_service": 0, "out_of_service": 0, "trains": [],
    "services": [], "age_s": 5, "source": "gtfs-realtime", "error": None,
    "ferries": [
        {"id": f"f-{b}", "vessel": f"V{b}", "route": "Devonport",
         "dest": "Devonport", "colour": COLOUR, "bearing": b,
         "lat": ferry_at(i)[0], "lon": ferry_at(i)[1], "fix_age_s": 4}
        for i, b in enumerate(BEARINGS)],
}

# Measure the painted pixels of one marker. The screenshot is decoded in
# the page (no Pillow needed in CI): any pixel that is not the magenta
# backdrop counts as glyph.
MEASURE_JS = """async ([b64, dpr, ox, oy]) => {
  const img = new Image();
  img.src = 'data:image/png;base64,' + b64;
  await img.decode();
  const c = document.createElement('canvas');
  c.width = img.width; c.height = img.height;
  const g = c.getContext('2d');
  g.drawImage(img, 0, 0);
  const d = g.getImageData(0, 0, c.width, c.height).data;
  let x0 = 1e9, y0 = 1e9, x1 = -1, y1 = -1, n = 0;
  for (let y = 0; y < c.height; y++) for (let x = 0; x < c.width; x++) {
    const i = (y * c.width + x) * 4;
    const r = d[i], gg = d[i + 1], bb = d[i + 2];
    // backdrop is #ff00ff; allow antialias tolerance
    const bg = r > 235 && gg < 25 && bb > 235;
    if (bg) continue;
    n++; if (x < x0) x0 = x; if (y < y0) y0 = y; if (x > x1) x1 = x; if (y > y1) y1 = y;
  }
  if (!n) return null;
  // 40x40 CSS-px occupancy mask centred on the anchor, sampled at each CSS
  // pixel's centre: rotation about the anchor must map it onto itself.
  const mask = [];
  for (let j = -20; j < 20; j++) for (let i = -20; i < 20; i++) {
    const x = Math.floor((ox + i + 0.5) * dpr), y = Math.floor((oy + j + 0.5) * dpr);
    if (x < 0 || y < 0 || x >= c.width || y >= c.height) { mask.push(0); continue; }
    const k = (y * c.width + x) * 4;
    mask.push(d[k] > 235 && d[k + 1] < 25 && d[k + 2] > 235 ? 0 : 1);
  }
  // device px -> CSS px, relative to the anchor (ox, oy are the anchor's
  // CSS offset inside the clip).
  return { w: (x1 - x0 + 1) / dpr, h: (y1 - y0 + 1) / dpr,
           left: x0 / dpr - ox, top: y0 / dpr - oy,
           right: (x1 + 1) / dpr - ox, bottom: (y1 + 1) / dpr - oy,
           cx: (x0 + x1 + 1) / 2 / dpr - ox, cy: (y0 + y1 + 1) / 2 / dpr - oy,
           n, mask };
}"""

M = 40   # mask side, CSS px


def rot90(mask):
    """Rotate a MxM row-major mask a quarter turn clockwise about its centre."""
    out = [0] * (M * M)
    for j in range(M):
        for i in range(M):
            # clockwise: (i, j) -> (M-1-j, i)
            out[i * M + (M - 1 - j)] = mask[j * M + i]
    return out


def agree(a, b):
    """Share of glyph pixels (in either mask) that both masks agree on."""
    both = sum(1 for x, y in zip(a, b) if x and y)
    either = sum(1 for x, y in zip(a, b) if x or y)
    return both / either if either else 0.0

PAD = 12   # clip margin around the icon box: catches drawing outside it


def measure(pg, el, dpr):
    """Bounding box of the painted glyph, CSS px relative to the anchor.

    The icon element's own overflow is visible, so we clip a margin around
    it: a glyph spilling OUT of its SVG would show up as an out-of-box bbox,
    and a glyph CROPPED by the SVG edge shows up as a bbox flush with it."""
    info = el.evaluate("""e => { const r = e.getBoundingClientRect();
        const m = e._leaflet_pos; return {x: r.x, y: r.y, w: r.width, h: r.height,
        ax: parseFloat(e.style.marginLeft || 0), ay: parseFloat(e.style.marginTop || 0)}; }""")
    # Leaflet places the icon at anchor - iconAnchor via negative margins.
    ax, ay = -info["ax"], -info["ay"]
    clip = {"x": info["x"] - PAD, "y": info["y"] - PAD,
            "width": info["w"] + 2 * PAD, "height": info["h"] + 2 * PAD}
    png = pg.screenshot(clip=clip, animations="disabled")
    m = pg.evaluate(MEASURE_JS, [base64.b64encode(png).decode(), dpr,
                                 PAD + ax, PAD + ay])
    m["box"] = (info["w"], info["h"])
    m["anchor"] = (ax, ay)
    return m, png


def run(br, device, skin):
    tag = f"{device}/{skin}"
    print(f"\n== {tag} ==")
    w, h, dpr = (390, 844, 3) if device == "phone" else (1280, 900, 1)
    ctx = br.new_context(viewport={"width": w, "height": h},
                         device_scale_factor=dpr,
                         has_touch=(device == "phone"),
                         is_mobile=(device == "phone"))
    ctx.add_init_script(
        "try { localStorage.setItem('pixelSkin', %s);"
        " localStorage.setItem('showFerries', '1'); } catch (e) {}"
        % json.dumps("1" if skin == "pixel" else "0"))
    ctx.route("**/api/trains*", lambda r: r.fulfill(
        status=200, content_type="application/json", body=json.dumps(FIXTURE)))
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(BASE, wait_until="load", timeout=60000)
    pg.wait_for_function(f"ferryMarkers.size === {len(BEARINGS)}", timeout=20000)
    pg.evaluate("""([lat, lon]) => {
        map.setView([lat, lon], 14, {animate: false});
        // Reference trains, same layer mechanics as live ones.
        window.__ref = [
          L.marker([lat - 0.012, lon - 0.004], {icon: icon('%s', 0, false, true, null, 3)}).addTo(map),
          L.marker([lat - 0.012, lon + 0.004], {icon: icon('%s', 90, false, true, null, 3)}).addTo(map),
        ];
        const s = document.createElement('style');
        s.textContent = `#map, .leaflet-container { background:#ff00ff !important; }
          .leaflet-tile-pane, .leaflet-overlay-pane, .leaflet-shadow-pane,
          .leaflet-tooltip-pane, .leaflet-control-container { visibility:hidden !important; }
          .leaflet-marker-icon { transition:none !important; }`;
        document.head.appendChild(s);
    }""" % (TRAIN, TRAIN), [CENTRE[0], CENTRE[1]])
    pg.wait_for_timeout(600)
    check(pg.evaluate("document.body.classList.contains('pixel')")
          == (skin == "pixel"), f"{tag}: skin is {skin}")

    trains = []
    for i in range(2):
        el = pg.evaluate_handle(f"window.__ref[{i}]._icon")
        trains.append(measure(pg, el, dpr)[0])
    tw, th = trains[0]["w"], trains[0]["h"]   # bow-up train
    print(f"    train glyph {trains[0]['w']:.1f}x{trains[0]['h']:.1f} px")

    ferries = {}
    shots = []
    for b in BEARINGS:
        el = pg.evaluate_handle(f"ferryMarkers.get('f-{b}')._icon")
        m, png = measure(pg, el, dpr)
        ferries[b] = m
        shots.append((b, png))
        print(f"    ferry {b:3d}°: glyph {m['w']:.1f}x{m['h']:.1f} px, "
              f"bbox L{m['left']:+.1f} T{m['top']:+.1f} R{m['right']:+.1f} "
              f"B{m['bottom']:+.1f}, centre ({m['cx']:+.1f},{m['cy']:+.1f}), "
              f"box {m['box'][0]:.0f}x{m['box'][1]:.0f} anchor {m['anchor']}")

    up = ferries[0]
    # Scale relative to the train, on the unrotated (bow up) ferry.
    rw, rh = up["w"] / tw, up["h"] / th
    check(0.9 <= rw <= 1.6 and 0.9 <= rh <= 1.6,
          f"{tag}: ferry glyph is train-scale ({up['w']:.1f}x{up['h']:.1f} vs "
          f"train {tw:.1f}x{th:.1f}; ratio {rw:.2f}x{rh:.2f}, want 0.9..1.6)")
    for b, m in ferries.items():
        bw, bh = m["box"]
        ax, ay = m["anchor"]
        inside = (m["left"] > -ax and m["top"] > -ay
                  and m["right"] < bw - ax and m["bottom"] < bh - ay)
        check(inside, f"{tag}: ferry {b}° glyph inside its {bw:.0f}x{bh:.0f} "
              f"box with a free edge (not cropped)")
        # Cardinal headings: the glyph's box is centred on the anchor. On a
        # diagonal an asymmetric shape's bounding box shifts even when it is
        # turned about its centre, so allow a little more there.
        lim = 1.5 if b % 90 == 0 else 2.5
        check(abs(m["cx"]) <= lim and abs(m["cy"]) <= lim,
              f"{tag}: ferry {b}° glyph centred on anchor "
              f"({m['cx']:+.1f},{m['cy']:+.1f}; limit {lim})")
        check((bw, bh) == (32, 32) and (ax, ay) == (16, 16),
              f"{tag}: ferry {b}° icon box 32x32 anchor 16,16")
    # Rotation about the anchor: the 90/180/270 degree glyphs must be the
    # bow-up glyph turned about the anchor (pixel art: exactly; smooth:
    # allowing antialiasing), and turning must actually change the drawing.
    want = 0.999 if skin == "pixel" else 0.85
    r = ferries[0]["mask"]
    for b in (90, 180, 270):
        r = rot90(r)
        a = agree(r, ferries[b]["mask"])
        check(a >= want, f"{tag}: ferry {b}° = bow-up turned {b}° about the "
              f"anchor (agreement {a:.3f}, want >= {want})")
    a = agree(ferries[0]["mask"], ferries[180]["mask"])
    check(a < 0.95, f"{tag}: bearing changes the drawing (0° vs 180° "
          f"agreement {a:.3f} < 0.95)")
    check(not errs, f"{tag}: no page errors {errs[:2]}")

    # Contact sheet: every ferry + the bow-up train, each clip upscaled to
    # ~6 sheet px per CSS px, pixelated, with its icon box (dashed, = the
    # tap box for ferries) and map anchor (cross) drawn over it.
    items = [[f"{b}°", base64.b64encode(p).decode(), 32] for b, p in shots]
    tpng = measure(pg, pg.evaluate_handle("window.__ref[0]._icon"), dpr)[1]
    items.append(["train", base64.b64encode(tpng).decode(), 40])
    sheet = pg.evaluate("""async ([items, scale, pad, dpr]) => {
      const imgs = [];
      for (const [label, b64, box] of items) {
        const i = new Image(); i.src = 'data:image/png;base64,' + b64;
        await i.decode(); imgs.push([label, i, box]);
      }
      const W = imgs.reduce((a, [, i]) => a + i.width * scale + 8, 0);
      const H = Math.max(...imgs.map(([, i]) => i.height * scale)) + 18;
      const c = document.createElement('canvas');
      c.width = W; c.height = H;
      const g = c.getContext('2d');
      g.imageSmoothingEnabled = false;
      g.fillStyle = '#fff'; g.fillRect(0, 0, W, H);
      let x = 0;
      for (const [label, i, box] of imgs) {
        const cw = i.width * scale, ch = i.height * scale, s = scale * dpr;
        g.drawImage(i, x, 0, cw, ch);
        g.strokeStyle = '#000'; g.lineWidth = 1; g.setLineDash([3, 3]);
        g.strokeRect(x + pad * s + .5, pad * s + .5, box * s - 1, box * s - 1);
        g.setLineDash([]);
        const ax = x + (pad + box / 2) * s, ay = (pad + box / 2) * s;
        g.beginPath(); g.moveTo(ax - 6, ay); g.lineTo(ax + 6, ay);
        g.moveTo(ax, ay - 6); g.lineTo(ax, ay + 6); g.stroke();
        g.fillStyle = '#000'; g.font = '13px monospace';
        g.fillText(label, x + 4, H - 4);
        x += cw + 8;
      }
      return c.toDataURL('image/png').split(',')[1];
    }""", [items, max(1, 6 // dpr), PAD, dpr])
    path = OUT / f"ferryicon_{device}_{skin}.png"
    path.write_bytes(base64.b64decode(sheet))
    # And the real map view, tiles back on, for a human eye.
    pg.evaluate("document.head.lastElementChild.remove()")
    pg.wait_for_timeout(800)
    pg.screenshot(path=str(OUT / f"ferryicon_{device}_{skin}_map.png"))
    ctx.close()


with sync_playwright() as p:
    br = p.chromium.launch(args=["--no-sandbox"])
    for device in ("phone", "desktop"):
        for skin in ("pixel", "default"):
            run(br, device, skin)
    br.close()

print(f"\n{len(PASSES)}/{len(PASSES) + len(FAILS)} passed")
sys.exit(1 if FAILS else 0)
