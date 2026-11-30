#!/usr/bin/env python3
"""Stage a TRAINS_CACHE payload so a KEYLESS dev server warm-starts with live
trains.

Why this exists: the Fleet screen's live-annotation path had never been
rendered in a browser. The dev server has no AT_API_KEY, so /api/fleet
returned live_count 0 and the gate could only assert what is true with an
empty live half. Pulling the production API key onto a dev box to fix that
would be the wrong trade -- so instead we reuse the mechanism the server
already has for surviving a restart: a staged cache, replayed with a fresh
timestamp so it passes CACHE_MAX_AGE_S (900 s).

The payload is the tracked fixture, annotated by the real service.py, so what
the browser renders is what the production code publishes -- not hand-written
JSON pretending to be a feed.
"""
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("ARCHIVE_DB", "off")

import feedback          # noqa: E402
import service           # noqa: E402

fx = ROOT / "tests" / "fixtures" / "parity_caps.json"
caps = json.loads(fx.read_text())
cap = caps[0] if isinstance(caps, list) else next(iter(caps.values()))
if isinstance(cap, dict) and "trains" in cap:
    d = cap
else:
    d = {"trains": cap} if isinstance(cap, list) else cap

trains = d.get("trains") or []
if not trains:
    raise SystemExit("fixture produced no trains -- refusing to stage an empty cache")

now = int(time.time())
d["ts"] = now
d["count"] = len(trains)
service.annotate(d, {}, feedback.set_number)
svs = d.get("services") or []
live_sets = {int(s) for sv in svs for s in (sv.get("set_nos") or [])}
if not live_sets:
    raise SystemExit("fixture published no services -- the live half would stay empty")

out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "output" / "warm_trains.json")
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(d))
print(f"staged {out}")
print(f"  ts={now} (fresh, inside the 900s warm-start window)")
print(f"  trains={len(trains)} services={len(svs)} live_sets={len(live_sets)}")
