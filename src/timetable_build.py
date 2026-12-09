"""Build-time timetable grids for rail lines and ferry routes.

Runs inside build_static.py at Docker BUILD time, from the same GTFS zip, and
writes output/timetables.json (server copy only; nothing here reaches the
browser as JSON). The server renders HTML from it; it never parses GTFS.

WHAT IS IN A GRID
-----------------
Per route, per direction: an ordered list of stops ("slots"), and the trips
that run on each DAY GROUP, with a scheduled departure time at every stop the
trip calls at. Every stop is included, because AT marks every stop_time with
timepoint=0 (measured 2026-12-09: rail and ferry alike), so GTFS offers no
"timing stop" subset to pick from; rail lines have at most 27 stations.

HOW DAYS ARE CHOSEN (MEASURED, NOT ASSUMED)
-------------------------------------------
A GTFS calendar does not say "the weekday timetable". It says which service_id
runs on which date, with calendar_dates.txt adding and removing dates. Picking
one "representative" date naively lands on a track closure or a holiday half
the time (Dec/Jan in Auckland is full of both).

So, per route: for every date in the window [build date, feed end], take the
set of trip_ids running that date (calendar + calendar_dates). For each day of
the week, the MODAL set over the window is that weekday's normal timetable.
Weekdays whose modal sets are identical are merged into one day group, so the
groups come out of the data:

  * rail (2026-12 feed): Mon-Thu, Fri (16-20 extra late trains), Sat, Sun
  * most ferries: Mon-Fri, Sat, Sun, or Mon-Fri only
  * Waiheke Island Direct: Mon/Thu/Fri vs Tue-Wed differ, and say so

The ticket asked for weekday/Saturday/Sunday; forcing that shape would either
hide Friday's late trains or show them on Monday. Every date where a route
does NOT run its weekday's normal timetable is recorded as an exception (and
if it matches another group exactly, e.g. Christmas Day running the Sunday
timetable, which one), so the page can say so instead of being wrong.

COMPACT ENCODING
----------------
Times are whole minutes after midnight (GTFS times past 24:00 stay > 1440).
A trip is [start_minute, profile_index, day_mask]; a profile is the list of
minute offsets from the trip's first call at each slot (null = does not call).
Rail trips share a handful of running-time profiles, so this is a fraction of
a raw grid.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import date, timedelta

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
        "saturday", "sunday")
DAY_SHORT = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_LONG = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
            "Saturday", "Sunday")

# Keep the file bounded even for a feed with a long, messy calendar.
MAX_EXCEPTIONS = 60
WINDOW_DAYS = 180

# Sanity floors, measured on the 2026-12 feed: rail lines run 126-208 trips
# per day type (Te Huia 2-6); 17 ferry routes. Same "about half" margin the
# geometry checks use.
REQUIRED_RAIL = ("S-C", "E-W", "O-W")
MIN_RAIL_TRIPS = 40
MIN_TT_FERRY_ROUTES = 8

_PLAT = re.compile(r"\s+\d+$")


def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")


def ferry_short(name: str) -> str:
    """'Ferry Terminal - Devonport' -> 'Devonport',
    'Half Moon Bay Sealink Ferry Terminal' -> 'Half Moon Bay Sealink'."""
    n = (name or "").strip()
    n = re.sub(r"^Ferry Terminal\s*-\s*", "", n)
    n = re.sub(r"\s+Ferry Terminal(\s*-.*)?$", "", n)
    return n.strip() or (name or "")


def rail_station(name: str) -> str:
    return _PLAT.sub("", (name or "").replace(" Train Station", "").strip())


def hms_minutes(s: str) -> int | None:
    try:
        h, m, _sec = s.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return None


def _ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def _iso(s: str) -> str:
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else s


def active_services(d: date, calendar: dict, added: dict, removed: dict) -> set:
    ds = _ymd(d)
    wd = DAYS[d.weekday()]
    out = {sid for sid, c in calendar.items()
           if c.get("start_date", "") <= ds <= c.get("end_date", "")
           and c.get(wd) == "1"}
    return (out - removed.get(ds, set())) | added.get(ds, set())


def day_label(days: list[int]) -> tuple[str, str, str]:
    """[0,1,2,3] -> ('Mon–Thu', 'mon-thu', 'Monday to Thursday')."""
    ds = sorted(days)
    special = {
        (0, 1, 2, 3, 4): ("Weekdays", "weekdays", "weekdays (Monday to Friday)"),
        (0, 1, 2, 3, 4, 5, 6): ("Every day", "daily", "every day"),
        (5, 6): ("Weekends", "weekends", "Saturdays and Sundays"),
    }
    if tuple(ds) in special:
        return special[tuple(ds)]
    if len(ds) == 1:
        d = ds[0]
        return (DAY_LONG[d], DAY_LONG[d].lower(), DAY_LONG[d] + "s")
    runs: list[list[int]] = []
    for d in ds:
        if runs and runs[-1][-1] == d - 1:
            runs[-1].append(d)
        else:
            runs.append([d])
    # Slugs are unique within a route: its groups are disjoint day sets and a
    # slug always starts with the group's first day.
    short, long_, slug = [], [], []
    for r in runs:
        a, b = r[0], r[-1]
        if len(r) == 1:
            short.append(DAY_SHORT[a]); long_.append(DAY_LONG[a])
        elif len(r) == 2:
            short.append(f"{DAY_SHORT[a]}, {DAY_SHORT[b]}")
            long_.append(f"{DAY_LONG[a]} and {DAY_LONG[b]}")
        else:
            short.append(f"{DAY_SHORT[a]}–{DAY_SHORT[b]}")
            long_.append(f"{DAY_LONG[a]} to {DAY_LONG[b]}")
        slug.append(DAY_SHORT[a].lower() if len(r) == 1
                    else f"{DAY_SHORT[a].lower()}-{DAY_SHORT[b].lower()}")
    return ", ".join(short), "-".join(slug), ", ".join(long_)


# ------------------------------------------------------------ slot alignment

def _lcs_merge(slots: list[str], pat: tuple[str, ...]) -> list[str]:
    """Insert the stops of `pat` that `slots` lacks, keeping both orders."""
    n, m = len(slots), len(pat)
    L = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            L[i][j] = (L[i + 1][j + 1] + 1 if slots[i] == pat[j]
                       else max(L[i + 1][j], L[i][j + 1]))
    out, i, j = [], 0, 0
    while i < n and j < m:
        if slots[i] == pat[j]:
            out.append(slots[i]); i += 1; j += 1
        elif L[i + 1][j] >= L[i][j + 1]:
            out.append(slots[i]); i += 1
        else:
            out.append(pat[j]); j += 1
    out.extend(slots[i:])
    out.extend(pat[j:])
    return out


def _embed(slots: list[str], pat: tuple[str, ...]) -> list[int] | None:
    """Slot index for each stop of `pat`, choosing the tightest embedding.

    Tightest matters for loops: the Southern Line passes Newmarket twice, and
    a short working "Newmarket > Remuera" belongs under the SECOND Newmarket
    column (next to Remuera), not the first one eight columns away.
    """
    n, m = len(slots), len(pat)
    INF = 10 ** 9
    cost = [[INF] * n for _ in range(m)]
    back = [[-1] * n for _ in range(m)]
    for j in range(n):
        if slots[j] == pat[0]:
            cost[0][j] = 0
    for i in range(1, m):
        for j in range(n):
            if slots[j] != pat[i]:
                continue
            for k in range(j):
                if cost[i - 1][k] < INF and cost[i - 1][k] + (j - k) < cost[i][j]:
                    cost[i][j] = cost[i - 1][k] + (j - k)
                    back[i][j] = k
    best = min(range(n), key=lambda j: cost[m - 1][j], default=None)
    if best is None or cost[m - 1][best] >= INF:
        return None
    idx = [0] * m
    j = best
    for i in range(m - 1, -1, -1):
        idx[i] = j
        j = back[i][j]
    return idx


def build_direction(trips: list[tuple[str, list[tuple[str, int]], int]]) -> dict:
    """trips: [(trip_id, [(slot_key, minute), ...], mask)] for ONE direction."""
    pats = Counter(tuple(k for k, _ in calls) for _, calls, _ in trips)
    order = sorted(pats, key=lambda p: (-pats[p], -len(p), p))
    slots: list[str] = list(order[0]) if order else []
    for p in order[1:]:
        if _embed(slots, p) is None:
            slots = _lcs_merge(slots, p)
    embeds = {p: _embed(slots, p) for p in order}

    rows = []
    for tid, calls, mask in trips:
        idx = embeds[tuple(k for k, _ in calls)]
        times: list[int | None] = [None] * len(slots)
        for (k, t), j in zip(calls, idx):
            times[j] = t
        rows.append((tid, times, mask))

    # Sort key: estimated time at the busiest slot, so a short working that
    # starts mid-line sits among the trains that pass that point at the same
    # time, rather than at the top because it starts late in the line.
    cover = Counter(j for _, times, _ in rows for j, t in enumerate(times) if t is not None)
    anchor = cover.most_common(1)[0][0] if cover else 0
    offs: dict[int, list[int]] = defaultdict(list)
    for _, times, _ in rows:
        if times[anchor] is None:
            continue
        for j, t in enumerate(times):
            if t is not None:
                offs[j].append(t - times[anchor])
    med = {j: sorted(v)[len(v) // 2] for j, v in offs.items()}

    def key(r):
        _tid, times, _m = r
        for j, t in enumerate(times):
            if t is not None and j in med:
                return (t - med[j], r[0])
        first = next(t for t in times if t is not None)
        return (first, r[0])

    rows.sort(key=key)
    profiles: list[list[int | None]] = []
    pidx: dict[tuple, int] = {}
    out_trips = []
    for _tid, times, mask in rows:
        start = next(t for t in times if t is not None)
        prof = tuple(None if t is None else t - start for t in times)
        if prof not in pidx:
            pidx[prof] = len(profiles)
            profiles.append(list(prof))
        out_trips.append([start, pidx[prof], mask])
    return {"slots": slots, "profiles": profiles, "trips": out_trips}


# ----------------------------------------------------------------- the build

def build_timetables(*, routes: dict, trips: list[dict], stop_times, stops_all: dict,
                     calendar: list[dict], calendar_dates: list[dict],
                     feed_info: dict, agencies: dict, today: date) -> dict:
    """Pure function over GTFS rows. `stop_times` is consumed once.

    `routes` is routes.txt keyed by route_id; `trips` is trips.txt rows for
    rail (route_type 2) and ferry (route_type 4) routes only.
    """
    cal = {c["service_id"]: c for c in calendar}
    added: dict[str, set] = defaultdict(set)
    removed: dict[str, set] = defaultdict(set)
    for d in calendar_dates:
        (added if d.get("exception_type") == "1" else removed)[d["date"]].add(d["service_id"])

    trip_by_id = {t["trip_id"]: t for t in trips}
    calls: dict[str, list[tuple[int, str, int]]] = defaultdict(list)
    for st in stop_times:
        tid = st["trip_id"]
        if tid not in trip_by_id:
            continue
        t = hms_minutes(st.get("departure_time") or st.get("arrival_time") or "")
        if t is not None:
            calls[tid].append((int(st["stop_sequence"]), st["stop_id"], t))

    def slot_of(sid: str, kind: str) -> tuple[str, str] | None:
        s = stops_all.get(sid)
        if not s:
            return None
        if kind == "rail":
            n = rail_station(s.get("stop_name", ""))
            return (n, n) if n else None
        par = stops_all.get((s.get("parent_station") or "").strip())
        if par and par.get("stop_code"):
            return par["stop_code"], ferry_short(par.get("stop_name", ""))
        if s.get("stop_code"):
            return s["stop_code"], ferry_short(s.get("stop_name", ""))
        return None

    # Window and per-date active services (computed once for all routes).
    fs = (feed_info.get("feed_start_date") or "").strip()
    fe = (feed_info.get("feed_end_date") or "").strip()
    starts = [c.get("start_date", "") for c in calendar] + [d["date"] for d in calendar_dates]
    ends = [c.get("end_date", "") for c in calendar] + [d["date"] for d in calendar_dates]
    fs = fs or (min(starts) if starts else _ymd(today))
    fe = fe or (max(ends) if ends else _ymd(today))
    w0 = max(today, date(int(fs[:4]), int(fs[4:6]), int(fs[6:8])))
    w1 = min(date(int(fe[:4]), int(fe[4:6]), int(fe[6:8])), w0 + timedelta(days=WINDOW_DAYS))
    dates = []
    d = w0
    while d <= w1:
        dates.append(d)
        d += timedelta(days=1)
    active = {d: active_services(d, cal, added, removed) for d in dates}

    by_route: dict[str, list[dict]] = defaultdict(list)
    for t in trips:
        by_route[t["route_id"]].append(t)

    out = {"version": (feed_info.get("feed_version") or "").strip(),
           "feed_start": _iso(fs), "feed_end": _iso(fe),
           "built": today.isoformat(),
           "window": [w0.isoformat(), w1.isoformat()],
           "rail": {}, "ferry": {}}

    for rid, rtrips in sorted(by_route.items()):
        r = routes.get(rid) or {}
        kind = {"2": "rail", "4": "ferry"}.get(r.get("route_type"))
        if not kind:
            continue
        short = r.get("route_short_name") or r.get("route_long_name") or rid

        # Each trip's CONTENT: direction + the (stop, minute) calls, and its
        # SERVICE identity: direction + stopping pattern + first departure.
        #
        # Days are compared on service identity, not trip_id or exact times:
        #  * AT publishes the same timetable under different service_ids and
        #    trip_ids (the Eastern Line's December and January Mon-Thu sets
        #    are different trip_ids with the same trains), and
        #  * from week to week AT nudges single stops of a few evening trains
        #    by a minute (measured: 3 of 96 Eastern Line trains, 1-2 minutes
        #    at 2-4 stations). Comparing exact times split Monday, Tuesday,
        #    Wednesday and Thursday into four "different" timetables.
        # The times SHOWN are each service's commonest exact variant over the
        # group's days, and `minor_variants` makes the page say so.
        names: dict[str, str] = {}
        content: dict[str, tuple] = {}
        ident: dict[str, tuple] = {}
        for t in rtrips:
            tid = t["trip_id"]
            seq = []
            for _s, sid, tm in sorted(calls.get(tid, [])):
                k = slot_of(sid, kind)
                if not k:
                    continue
                names[k[0]] = k[1]
                if seq and seq[-1][0] == k[0]:
                    continue          # two piers/platforms of one place in a row
                seq.append((k[0], tm))
            if len(seq) >= 2:
                did = t.get("direction_id") or "0"
                content[tid] = (did, tuple(seq))
                ident[tid] = (did, tuple(k for k, _ in seq), seq[0][1])
        tids_by_service: dict[str, list[str]] = defaultdict(list)
        for t in rtrips:
            if t["trip_id"] in content:
                tids_by_service[t["service_id"]].append(t["trip_id"])

        day_tids = {d: [tid for s in active[d] for tid in tids_by_service.get(s, ())]
                    for d in dates}
        sigs = {d: frozenset(ident[tid] for tid in day_tids[d]) for d in dates}
        modal: dict[int, frozenset] = {}
        for wd in range(7):
            c = Counter(sigs[d] for d in dates if d.weekday() == wd)
            if c:
                modal[wd] = c.most_common(1)[0][0]
        groups: list[dict] = []
        gsig: list[frozenset] = []
        for wd in range(7):
            s = modal.get(wd)
            if not s:
                continue
            if s in gsig:
                groups[gsig.index(s)]["days"].append(wd)
            else:
                gsig.append(s)
                groups.append({"days": [wd]})
        if not groups:
            continue
        mask: dict[tuple, int] = defaultdict(int)
        minor_variants = False
        for gi, (g, s) in enumerate(zip(groups, gsig)):
            g["label"], g["slug"], g["long"] = day_label(g["days"])
            gdates = [d for d in dates if d.weekday() in g["days"] and sigs[d] == s]
            g["date"] = gdates[0].isoformat()
            g["n"] = len(s)
            votes: dict[tuple, Counter] = defaultdict(Counter)
            day_sets = []
            for d in gdates:
                exact = {}
                for tid in day_tids[d]:
                    exact.setdefault(ident[tid], content[tid])
                for i, c in exact.items():
                    votes[i][c] += 1
                day_sets.append(frozenset(exact.values()))
            chosen = {i: v.most_common(1)[0][0] for i, v in votes.items()}
            shown = frozenset(chosen.values())
            if any(ds != shown for ds in day_sets):
                minor_variants = True
            for c in shown:
                mask[c] |= 1 << gi

        exceptions = []
        for d in dates:
            wd = d.weekday()
            if wd in modal and sigs[d] != modal[wd]:
                s = sigs[d]
                same = (groups[gsig.index(s)]["slug"] if s in gsig
                        else ("none" if not s else "other"))
                exceptions.append([d.isoformat(), same])
            elif wd not in modal and sigs[d]:
                exceptions.append([d.isoformat(), "other"])
        exceptions = exceptions[:MAX_EXCEPTIONS]

        dirs_in: dict[str, list] = defaultdict(list)
        for k in sorted(mask):
            did, seq = k
            dirs_in[did].append((f"{did}|{seq[0][1]}|{seq[0][0]}|{seq[-1][1]}", list(seq), mask[k]))

        dirs = []
        used_slugs: set[str] = set()
        for did in sorted(dirs_in):
            dtrips = dirs_in[did]
            grid = build_direction(dtrips)
            ends_ = Counter((seq[0][0], seq[-1][0]) for _, seq, _ in dtrips)
            (o, e), _n = ends_.most_common(1)[0]
            frm, to = names.get(o, o), names.get(e, e)
            slug = (slugify(f"{frm}-to-{to}") if o != e else slugify(f"{frm}-round-trip"))
            if slug in used_slugs:
                slug = f"{slug}-{did}"
            used_slugs.add(slug)
            grid.update({"id": did, "from": frm, "to": to, "slug": slug,
                         "names": [names.get(k, k) for k in grid["slots"]]})
            dirs.append(grid)
        if not dirs:
            continue
        entry = {"route_id": rid, "groups": groups, "dirs": dirs,
                 "exceptions": exceptions, "minor_variants": minor_variants,
                 "agency": (agencies.get(r.get("agency_id") or "") or {}).get("agency_name", "")}
        out[kind][short] = entry

    _name_ferries(out["ferry"])
    return out


def _name_ferries(ferry: dict) -> None:
    """Human names and URL slugs for ferry routes.

    AT's ferry route_short_name/long_name are bare codes ("DEV", "MTIA"), so
    a route is named by its ends, from direction 0's commonest trip:
    "Devonport – Downtown". Three Waiheke routes share those ends (Fullers360
    twice, Island Direct once), so collisions add the operator, then the
    route code. Busiest route first, so the main service gets the clean slug.
    """
    def size(code):
        return sum(len(d["trips"]) for d in ferry[code]["dirs"])

    taken: set[str] = set()
    for code in sorted(ferry, key=lambda c: (-size(c), c)):
        e = ferry[code]
        d0 = e["dirs"][0]
        name = (f"{d0['from']} – {d0['to']}" if d0["from"] != d0["to"]
                else f"{d0['from']} round trip")
        cands = [(name, slugify(name))]
        if e.get("agency"):
            cands.append((f"{name} ({e['agency']})", slugify(f"{name} {e['agency']}")))
        cands.append((f"{name} ({code})", slugify(f"{name} {code}")))
        nm, sl = cands[-1]
        for nm, sl in cands:
            if sl not in taken:
                break
        taken.add(sl)
        e["name"], e["slug"] = nm, sl


def sanity_problems(tt: dict) -> list[str]:
    problems = []
    rail = tt.get("rail") or {}
    for line in REQUIRED_RAIL:
        e = rail.get(line)
        n = sum(len(d.get("trips") or []) for d in (e or {}).get("dirs", []))
        if n < MIN_RAIL_TRIPS:
            problems.append(f"timetable for rail line {line} has {n} trips (minimum {MIN_RAIL_TRIPS})")
    if len(tt.get("ferry") or {}) < MIN_TT_FERRY_ROUTES:
        problems.append(f"only {len(tt.get('ferry') or {})} ferry timetables (minimum {MIN_TT_FERRY_ROUTES})")
    return problems
