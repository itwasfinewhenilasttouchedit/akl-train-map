#!/usr/bin/env python3
"""Replay the AMP 593 ride (2026-12-08 07:13Z) through the ride matcher.

The fixture is every train the archive recorded between 07:10 and 07:20Z
(tests/fixtures/ride_593_archive.json, pulled read-only from production's archive.db).
A perfect phone track is synthesised from 593's OWN fixes and starts at its
last stationary Morningside fix (feed_ts 1796713981), which is exactly the
case that failed in production: the newest feed fix is a speed-0 platform fix
while the phone is already pulling away.

Two feed-timing modes per probe (probes every 5 s from 15 s, as the client):
  lead30  history = fixes with feed_ts <= newest phone sample - 30 s
  polls   history = polls with poll_ts <= newest phone sample (real AT lag)

Run directly for the assertions; ``--table`` prints the per-probe table, and
``RIDE_SERVER=/path/to/server.py`` replays another matcher (for before/after).
"""
import importlib.util
import json
import math
import os
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
os.environ.setdefault("FEEDBACK_DB", str(Path(tempfile.mkdtemp(prefix="ride-replay-")) / "state.db"))
os.environ.setdefault("FLEET_COOKIE_SECURE", "0")

if os.environ.get("RIDE_SERVER"):
    spec = importlib.util.spec_from_file_location("server_under_test", os.environ["RIDE_SERVER"])
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
else:
    import server

FIXTURE = root.parent / "tests" / "fixtures" / "ride_593_archive.json"
DOC = json.loads(FIXTURE.read_text())
COLS = DOC["columns"]
ROWS = [dict(zip(COLS, r)) for r in DOC["rows"]]
POLLS = sorted({r["poll_ts"] for r in ROWS})
STATIONARY_START = 1796713981  # 593's last speed-0 fix at Morningside (poll 1796714008, age 27)


def bare(unit):
    return unit.split()[-1]


def payload(poll_ts):
    rows = [r for r in ROWS if r["poll_ts"] == poll_ts]
    trains, services, seen = [], [], set()
    by_no = {bare(r["unit"]): r for r in rows}
    for r in rows:
        trains.append({"id": r["unit"], "unit": r["unit"], "lat": r["lat"], "lon": r["lon"],
                       "speed_kmh": None if r["speed_dkmh"] is None else r["speed_dkmh"] / 10,
                       "bearing": r["bearing"], "fix_age_s": r["fix_age_s"] or 0,
                       "line": r["route"], "dest": r["dest"]})
    for r in rows:
        no = bare(r["unit"])
        if no in seen:
            continue
        partner = r["partner"]
        if partner and partner in by_no:
            front, rear = (r, by_no[partner]) if (r["pos"] or 1) == 1 else (by_no[partner], r)
            sets = [bare(front["unit"]), bare(rear["unit"])]
            services.append({"lead_id": front["unit"], "set_nos": sets, "units": [front["unit"], rear["unit"]]})
            seen.update(sets)
        else:
            services.append({"lead_id": r["unit"], "set_nos": [no], "units": [r["unit"]]})
            seen.add(no)
    return {"ts": poll_ts, "trains": trains, "services": services}


def fixes(unit):
    out = {}
    for r in ROWS:
        if r["unit"] == unit:
            out[r["poll_ts"] - (r["fix_age_s"] or 0)] = (r["lat"], r["lon"])
    return sorted(out.items())


def phone_track(unit, start, end, accuracy=8.0):
    """1 Hz phone samples linearly interpolated between the unit's own fixes."""
    fx = fixes(unit)
    out = []
    for ts in range(int(start), int(end) + 1):
        for (ta, a), (tb, b) in zip(fx, fx[1:]):
            if ta <= ts <= tb:
                f = (ts - ta) / (tb - ta)
                out.append({"timestamp": float(ts), "lat": a[0] + (b[0] - a[0]) * f,
                            "lon": a[1] + (b[1] - a[1]) * f, "accuracy": accuracy,
                            "speed": None, "heading": None})
                break
    return out


def load_history(now, mode):
    server._POSITION_HISTORY.clear()
    for poll in POLLS:
        if poll <= now + (60 if mode == "lead30" else 0):
            server._record_position_history(payload(poll))
    if mode == "lead30":
        for sn in list(server._POSITION_HISTORY):
            server._POSITION_HISTORY[sn] = [p for p in server._POSITION_HISTORY[sn] if p["feed_ts"] <= now - 30]
            if not server._POSITION_HISTORY[sn]:
                del server._POSITION_HISTORY[sn]


def probe(unit, start, elapsed, mode, restricted=None):
    now = start + elapsed
    load_history(now, mode)
    samples = phone_track(unit, start, now)
    reason, cands = server._match(samples, restricted)
    newest = max((p["feed_ts"] for p in server._POSITION_HISTORY.get(int(bare(unit)), [])), default=None)
    return reason, [c["set_no"] for c in cands], (now - newest if newest else None)


def table(unit="AMP 593", start=STATIONARY_START, probes=range(15, 95, 5)):
    out = {}
    for mode in ("lead30", "polls"):
        out[mode] = [(e,) + probe(unit, start, e, mode) for e in probes]
    return out


if __name__ == "__main__":
    t = table()
    if "--table" in sys.argv:
        for mode, rows in t.items():
            print(f"[{mode}] elapsed  reason  candidates  lead_s")
            for e, reason, cands, lead in rows:
                print(f"  {e:3d}s  {reason:16s} {cands}  {lead}")
        sys.exit(0)
    checks = 0

    def check(cond, msg):
        global checks
        if not cond:
            raise AssertionError(msg)
        checks += 1

    # 1. With a constant 30 s feed lead from a stationary fix, the ride matches
    #    by the first probe at >= 20 s and keeps matching afterwards.
    lead = {e: (r, c, l) for e, r, c, l in t["lead30"]}
    # Fixes are ~20 s apart, so "newest fix <= now - 30" means a 30-50 s lead:
    # at least as hard as the 30 s the ticket asks for.
    check(all(l >= 30 for _, _, l in lead.values()), "lead30 mode must lead by >= 30 s")
    first20 = min(e for e in lead if e >= 20)
    check(lead[first20][0] == "ok" and 593 in lead[first20][1], f"593 not matched at {first20}s: {lead[first20]}")
    for e, (r, c, _) in lead.items():
        if e >= first20:
            check(r == "ok" and 593 in c, f"lead30 lost the match at {e}s: {r} {c}")
            # Only 593 and its coupled partner 932; never the in-bound trains
            # that pass on the other track.
            check(set(c) <= {593, 932}, f"lead30 {e}s offered unrelated trains: {c}")
    # 2. Real poll timing (AT lag 15-56 s) also matches from the first probe
    #    whose track has moved 100 m, and never drops it later.
    polls = {e: (r, c, l) for e, r, c, l in t["polls"]}
    first_ok = min((e for e, (r, c, _) in polls.items() if r == "ok"), default=None)
    check(first_ok is not None and first_ok <= 30, f"real-poll replay matched too late: {first_ok}")
    for e, (r, c, _) in polls.items():
        if e >= first_ok:
            check(r == "ok" and 593 in c and set(c) <= {593, 932}, f"polls {e}s: {r} {c}")
        else:
            check(r in {"not_moving", "too_short", "awaiting_feed", "no_train_nearby"}, f"polls {e}s: {r}")
    # 3. Per-set rule: the front (593) rider's track restricted to 593 matches;
    #    932 has its own history (never 593's fix copied in).
    r, c, _ = probe("AMP 593", STATIONARY_START, 60, "polls", restricted=593)
    check(r == "ok" and c == [593], f"restricted 593: {r} {c}")
    load_history(STATIONARY_START + 60, "polls")
    check(server._POSITION_HISTORY[593][-1]["lon"] != server._POSITION_HISTORY[932][-1]["lon"], "932 borrowed 593's fix")
    # 4. Negative: a phone on a different line (S-C Newmarket, AMP 1020, >= 2 km
    #    from 593's whole path) is never matched to 593/932.
    d_min = min(server._distance_m(a[0], a[1], b[0], b[1])
                for _, a in fixes("AMP 1020") for _, b in fixes("AMP 593"))
    check(d_min >= 2000, f"negative track only {d_min:.0f} m from 593")
    for e in (20, 30, 45, 60, 90):
        for mode in ("lead30", "polls"):
            r, c, _ = probe("AMP 1020", 1796713900, e, mode)
            check(593 not in c and 932 not in c, f"1020 track matched 593/932 at {e}s {mode}: {c}")
            r, c, _ = probe("AMP 1020", 1796713900, e, mode, restricted=593)
            check(r != "ok", f"1020 track accepted for restricted 593 at {e}s {mode}: {r}")
    # 5. Negative, same geometry shifted 2.5 km east (a parallel street): rejected.
    load_history(STATIONARY_START + 60, "polls")
    shifted = [dict(s, lon=s["lon"] + 2500 / (111320 * math.cos(math.radians(s["lat"]))))
               for s in phone_track("AMP 593", STATIONARY_START, STATIONARY_START + 60)]
    r, c = server._match(shifted, 593)
    check(r != "ok", f"track 2.5 km away accepted: {r} {c}")
    # 6. "Can take up to a minute" (the probe copy): start the phone at every
    #    7th second of the window. The slowest starts are the ones made while
    #    the train is still dwelling at a platform (no movement to match yet).
    worst = 0
    for start in range(1796713850, 1796714300, 7):
        first = next((e for e in range(15, 185, 5)
                      if (lambda r: r[0] == "ok" and 593 in r[1])(probe("AMP 593", start, e, "polls"))), None)
        check(first is not None, f"start {start}: never matched within 3 minutes")
        worst = max(worst, first)
    check(worst <= 75, f"slowest start took {worst}s")
    print(f"ride replay checks passed: {checks} (slowest start matched at {worst}s)")
