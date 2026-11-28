#!/usr/bin/env python3
"""Seed a dev ARCHIVE_DB and FEEDBACK_DB so the Fleet gate can see real rows.

Why this exists: `src/shot_fleet.py` must assert the status glyph BOTH ways --
a warning triangle for a unit with an open negative report, a tick for one
without. Neither a keyless dev server (no reports, no live trains) nor the CI
container (empty archive, no reports) produces both states on its own, and
waiting for a real rider to file a complaint is not a gate.

So the gate is fixture-driven for the glyph (it drives the real `flRow()` with
synthetic payloads, in the browser), and this script additionally populates a
dev server with REAL archive rows and REAL reports through the real modules, so
the end-to-end path is exercised too rather than only the renderer.

Usage:
  .venv/bin/python src/stage_fleet_dev.py /tmp/fleetdev2
then run the server with ARCHIVE_DB/FEEDBACK_DB/TRAINS_CACHE pointed there.

Reports written: one fault (so a triangle must appear) and one PRAISE on a
different set (so the tick must survive praise -- the exact confusion this
column is shaped to avoid). Nothing else is touched.
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/fleetdev2")
out.mkdir(parents=True, exist_ok=True)
os.environ["ARCHIVE_DB"] = str(out / "archive.db")
os.environ["FEEDBACK_DB"] = str(out / "feedback.db")

import archive          # noqa: E402
import feedback         # noqa: E402

caps = json.loads((ROOT / "tests" / "fixtures" / "parity_caps.json").read_text())
a = archive.init(out / "archive.db")
if a is None:
    raise SystemExit("could not open the dev archive")

# THE CAPTURE IS SIX POLLS INSIDE TWO MINUTES, so recorded as-is it produces
# ONE local day -- and then "the unit page shows per-day history" is an
# assertion about a single bar, which cannot distinguish a working strip from
# one that renders only the first element.
#
# So each capture is recorded at a whole-day offset. THIS IS A GATE FIXTURE
# AND ITS TIMESTAMPS ARE SYNTHETIC: it exists to give the renderer several
# days to draw, and it is written to a temp dev DB, never to the real archive.
# No claim about real history is derived from it -- the real per-day numbers
# come from the real archive through the same code path.
DAY = 86400
rows = 0
for i, cap_i in enumerate(caps):
    shifted = json.loads(json.dumps(cap_i))
    off = (len(caps) - 1 - i) * DAY
    if shifted.get("ts"):
        shifted["ts"] = int(shifted["ts"]) - off
    for t in (shifted.get("trains") or []):
        for k in ("ts", "fix_ts"):
            if t.get(k):
                t[k] = int(t[k]) - off
    rows += a.record(shifted)
if not rows:
    raise SystemExit("fixture recorded no rows -- refusing to stage an empty archive")

fleet = a.fleet()
sets = sorted({feedback.set_number(r["label"]) for r in fleet
               if feedback.set_number(r["label"]) is not None})
if len(sets) < 2:
    raise SystemExit(f"need at least two sets to seed both glyph states ({sets})")

feedback.init_db()
bad, praise = sets[0], sets[1]
feedback.add_report(unit=f"AM {bad}", category="smell", severity=3,
                    car_pos=2, consist=3)
feedback.add_report(unit=f"AM {praise}", category="praise", severity=1)
summary = feedback.summary(None)
print(f"archive  {out / 'archive.db'}  rows={rows} labels={len(fleet)} sets={len(sets)}")
print(f"feedback {out / 'feedback.db'}")
print(f"  fault  on AM {bad}:    n_neg={summary.get(str(bad), {}).get('n_neg')}"
      f" -> must render a warning triangle")
print(f"  praise on AM {praise}: n_neg={summary.get(str(praise), {}).get('n_neg')}"
      f" n_praise={summary.get(str(praise), {}).get('n_praise')}"
      f" -> must still render a tick")

# ---- the warm TRAINS_CACHE, with HALF the fleet deliberately withheld ----
# `src/stage_warm_cache.py` stages the whole capture, which makes every
# archived set live -- and then "shows an em dash when the unit is not
# running" is an assertion about an empty set. Roughly half the real fleet is
# not running at any moment (~50 of 95 on production), so the dev payload
# reproduces that rather than a situation that never occurs.
#
# WHOLE COUPLED GROUPS are dropped, never one half of a 6-car: removing one
# half leaves a trailing half whose partner has vanished, which service.py
# would rightly treat as a different situation and which does not occur in
# the feed.
import service          # noqa: E402

cap = json.loads(json.dumps(caps[-1]))
trains = cap.get("trains") or []
groups: dict = {}
for t in trains:
    sn = feedback.set_number(t.get("unit"))
    psn = feedback.set_number(t.get("partner_set"))
    key = tuple(sorted(x for x in (sn, psn) if x)) or (id(t),)
    groups.setdefault(key, []).append(t)
keys = sorted(groups, key=lambda k: str(k))
keep_keys = keys[: max(1, len(keys) // 2)]
kept = [t for k in keep_keys for t in groups[k]]
if not kept:
    raise SystemExit("withholding left no trains -- refusing to stage an empty cache")

import time            # noqa: E402
cap["trains"] = kept
cap["ts"] = int(time.time())
cap["count"] = len(kept)
service.annotate(cap, {}, feedback.set_number)
svs = cap.get("services") or []
live_sets = {int(s) for sv in svs for s in (sv.get("set_nos") or [])}
not_running = [s for s in sets if s not in live_sets]
if not live_sets or not not_running:
    raise SystemExit(
        f"need BOTH running and not-running sets for the dash assertions "
        f"(live={len(live_sets)} not_running={len(not_running)})")
(out / "last_trains.json").write_text(json.dumps(cap))
print(f"cache    {out / 'last_trains.json'}  trains={len(kept)} "
      f"services={len(svs)}")
print(f"  running     {len(live_sets)} sets -> line + speed must render")
print(f"  NOT running {len(not_running)} sets -> both columns must be em dashes")
