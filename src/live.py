"""Live Auckland train positions from AT's GTFS-Realtime vehicle feed.

This is the real thing: actual GPS positions reported by the trains, with
heading, speed, occupancy and the **unit number** (e.g. "AMP 973"). It needs a
registered AT API key — free from https://dev-portal.at.govt.nz — supplied as
AT_API_KEY, or pulled from an external key manager (see secret_key()).

One request to /realtime/legacy/vehiclelocations returns every vehicle in
Auckland (~1500); we keep the rail ones. Each in-service entity carries a
trip_id, so the GTFS schedule built by build_static.py tells us which station
is next and when it is due — no departures polling at all.

We show the whole rail fleet, not just trains in service. A vehicle with a rail
`trip` is a passenger service and gets a line colour, destination and ETA. A
vehicle whose label marks it as a train unit (AMP…) but which carries no trip
is stabled stock, an empty-stock move or a depot shunt: real and worth plotting,
but with no destination to claim, so it is flagged `in_service: False` and put
on a separate pseudo-line that the UI can filter off.

If no key is configured, fall back to live_infer.collect(), the keyless
departures-interpolation method. The map works either way; with a key it's GPS.
"""
from __future__ import annotations

import os
import json
import math
import time
import logging
import asyncio
from pathlib import Path
from datetime import datetime, timezone

import httpx

import feed_client
import gtfs_time

LOG = logging.getLogger("akl.live")

ROOT = Path(__file__).resolve().parent.parent
GEO = json.loads((ROOT / "output" / "rail_geo.json").read_text())
STOPS: dict[str, dict] = GEO["stops"]
SHAPES: dict[str, list] = GEO["shapes"]
SHAPE_CUM: dict[str, list] = GEO["shape_cum"]
ROUTES: dict[str, dict] = GEO["routes"]
TRIPS: dict[str, dict] = GEO.get("trips", {})
# Ferry metadata is baked alongside rail geometry, but ferries remain a wholly
# separate payload/layer so no train-only view or count changes meaning.
FERRY_ROUTES: dict[str, dict] = GEO.get("ferry_routes", {})
FERRY_TRIPS: dict[str, dict] = GEO.get("ferry_trips", {})
FERRY_ROUTE_IDS = set(FERRY_ROUTES)

# Ferry terminals/piers/schedules for the terminal departure board — a
# DIFFERENT payload from FERRY_ROUTES/FERRY_TRIPS above (those are keyed by
# route_id/trip_id for the live vessel layer; this is keyed by terminal
# stop_code, same relationship GEO's "trips" has to journey.departures_at()).
# Loaded tolerantly: the ferry terminal layer is off-by-default and optional,
# so a checkout or test run that has not built output/ferry_geo.json yet must
# still be able to import this module.
try:
    FERRY_GEO: dict = json.loads((ROOT / "output" / "ferry_geo.json").read_text())
except (OSError, json.JSONDecodeError):
    FERRY_GEO = {}

BASE = "https://api.at.govt.nz"
VEHICLES = f"{BASE}/realtime/legacy/vehiclelocations"
TRIPUPDATES = f"{BASE}/realtime/legacy/tripupdates"

# Trip updates are fetched at 1/3 the rate of positions. See fetch_both() for
# the reasoning; in short, a `delay` is stable over minutes while a position is
# not, and AT's free tier allows 35,000 calls/month. Mutable list rather than
# two module globals so fetch_both() can write it without a `global`.
# [0] = fetch time, [1] = last good entity list (None until the first success).
UPDATES_TTL_S = 60
_updates_cache: list = [0.0, None]
RAIL_ROUTE_IDS = {"S-C-201", "E-W-201", "O-W-201", "HUIA-404"}
STOP_IDS: dict[str, str] = GEO.get("stop_ids", {})
NZ = gtfs_time.AKL                        # Pacific/Auckland

# Rail units identify themselves by label prefix. Verified against a full feed
# snapshot: of 1400+ vehicles, exactly 85 carried an AMP label and every one of
# the 20 vehicles holding a rail trip was AMP-labelled — no bus or ferry uses
# the prefix, so this is a safe way to find train units that have no trip
# assigned. AMA is included defensively (AT has used it for rail stock).
RAIL_UNIT_PREFIXES = ("AMP", "AMA")

# A vehicle whose GPS fix is older than this is stale — it has probably stopped
# reporting (end of run, depot, dead radio). Dropping them keeps ghosts off the map.
MAX_FIX_AGE_S = 180
# Out-of-service units sit still for long stretches and report less often, so
# they get a looser limit; without it, stabled trains would flicker on and off.
OOS_MAX_FIX_AGE_S = 3600

# Pseudo-route for units with no trip, so they get a legend row and a filter
# toggle of their own alongside the four real lines.
OOS_ROUTE = "OOS"
OOS_NAME = "Not in service"
OOS_COLOUR = "#6b7684"


_KEY_CACHE: dict = {"key": None, "at": 0.0}
KEY_TTL_S = 900          # re-read periodically so a rotated key is picked up


def api_key() -> str | None:
    """AT_API_KEY, or a key fetched from an external key manager.

    CR_SECRET_URL + CR_SECRET_TOKEN let the container hold only a scoped,
    revocable token instead of the API key itself. Cached for KEY_TTL_S so we
    don't hit the key manager on every poll — but not forever, so rotating the
    secret takes effect without a redeploy.
    """
    k = (os.environ.get("AT_API_KEY") or "").strip()
    if k:
        return k
    now = time.time()
    if _KEY_CACHE["key"] and now - _KEY_CACHE["at"] < KEY_TTL_S:
        return _KEY_CACHE["key"]
    url, tok = os.environ.get("CR_SECRET_URL"), os.environ.get("CR_SECRET_TOKEN")
    if url and tok:
        try:
            r = httpx.get(url, headers={"Authorization": f"Bearer {tok}"}, timeout=15)
            if r.status_code == 200:
                v = (r.json().get("value") or "").strip()
                if v:
                    if v != _KEY_CACHE["key"]:
                        LOG.info("AT key loaded from an external key manager")
                    _KEY_CACHE.update(key=v, at=now)
                    return v
            LOG.warning("key manager returned %s: %s", r.status_code, r.text[:120])
        except Exception as e:
            LOG.warning("key manager unreachable: %s", e)
        # A cached key beats no key at all if the key manager is briefly down.
        if _KEY_CACHE["key"]:
            LOG.info("using the cached AT key")
            return _KEY_CACHE["key"]
    return None


def bearing(a, b) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlo = lo2 - lo1
    y = math.sin(dlo) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def haversine(a, b) -> float:
    (la1, lo1), (la2, lo2) = a, b
    p = math.pi / 180
    dla, dlo = (la2 - la1) * p, (lo2 - lo1) * p
    h = math.sin(dla / 2) ** 2 + math.cos(la1 * p) * math.cos(la2 * p) * math.sin(dlo / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def snap_to_shape(shape_id: str, lat: float, lon: float) -> float | None:
    """Distance along a shape of the nearest vertex to a point (metres)."""
    poly, cum = SHAPES.get(shape_id), SHAPE_CUM.get(shape_id)
    if not poly:
        return None
    tgt = (lat, lon)
    best_i = min(range(len(poly)), key=lambda i: haversine(poly[i], tgt))
    return cum[best_i]


def unit_label(raw: str) -> str | None:
    """"AMP        973" -> "AMP 973". AT pads the label with spaces."""
    s = " ".join((raw or "").split())
    return s or None


def is_rail_unit(unit: str | None) -> bool:
    """Is this vehicle label a train unit? Used to catch units with no trip."""
    return bool(unit) and unit.upper().startswith(RAIL_UNIT_PREFIXES)


def nearest_station(lat: float, lon: float) -> tuple[str | None, float | None]:
    """Closest rail station to a point, and the distance in metres.

    Out-of-service units have no trip and therefore no origin/destination, so
    the only useful thing to say about where they are is which station or depot
    they are sitting near.
    """
    best, best_d = None, None
    for code, s in STOPS.items():
        d = haversine((lat, lon), (s["lat"], s["lon"]))
        if best_d is None or d < best_d:
            best, best_d = code, d
    return best, best_d


def station(code: str | None) -> str | None:
    """Station name without the trailing platform number.

    GTFS stop names for rail are per-platform ("Newmarket 4"), which reads oddly
    as a destination. Platform is surfaced separately.
    """
    if not code:
        return None
    n = STOPS.get(code, {}).get("name")
    if not n:
        return None
    parts = n.rsplit(" ", 1)
    return parts[0] if len(parts) == 2 and parts[1].isdigit() else n


def platform_of(code: str | None) -> str | None:
    n = STOPS.get(code or "", {}).get("name") or ""
    parts = n.rsplit(" ", 1)
    return parts[1] if len(parts) == 2 and parts[1].isdigit() else None


def num(v) -> float | None:
    """AT's JSON is inconsistent: bearing/speed arrive as a number OR a string
    (and occasionally ""). Coerce to float, or None if it isn't a number."""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def service_seconds(now: float, service_date=None) -> float:
    """`now` as seconds on a service date's GTFS clock (default: the Auckland
    civil date). See gtfs_time.service_day_origin."""
    return now - gtfs_time.service_day_origin(
        service_date or gtfs_time.local(now).date()).timestamp()


def resolve_service_date(trip: dict, now: float, *, start_dates=(), event=None,
                         relationship=None, calendar: dict | None = None):
    """The service date this run of `trip` belongs to, or None when the
    calendar and realtime evidence do not settle it. `calendar` defaults to the
    rail geometry; ferries pass FERRY_GEO."""
    return gtfs_time.resolve_service_date(
        trip.get("calls") or [], now, trip=trip,
        calendar=GEO if calendar is None else calendar,
        start_dates=start_dates, event=event, relationship=relationship)


_RESOLVE = object()       # "work the date out from the schedule alone"


def preceding(trip: dict, nxt_code: str, lat: float, lon: float):
    """Given the authoritative next stop, find the one before it on this trip
    and how far along that hop the train is. Returns (prev_code, progress)."""
    calls = trip.get("calls") or []
    idx = next((i for i, c in enumerate(calls) if c[0] == nxt_code), None)
    if idx is None or idx == 0:
        return None, None
    prev_code = calls[idx - 1][0]
    a, b = STOPS.get(prev_code), STOPS.get(nxt_code)
    if not a or not b:
        return prev_code, None
    total = haversine((a["lat"], a["lon"]), (b["lat"], b["lon"]))
    if total <= 0:
        return prev_code, None
    done = haversine((a["lat"], a["lon"]), (lat, lon))
    return prev_code, min(max(done / total, 0.0), 1.0)


def next_after(trip: dict, last_code: str, lat: float, lon: float, now: float,
               delay: float, service_date=_RESOLVE):
    """Next stop after the one just departed, with a delay-adjusted ETA.

    (prev_code, next_code, due_ts, progress). `delay` comes from the live trip
    update and is added to the timetable, which is what makes the ETA honest.
    With service_date None (unsettled) due_ts is None.
    """
    if service_date is _RESOLVE:
        service_date = resolve_service_date(trip, now)
    calls = trip.get("calls") or []
    i = next((k for k, c in enumerate(calls) if c[0] == last_code), None)
    if i is None or i + 1 >= len(calls):
        return last_code, None, None, None
    prev_code, nxt_code = calls[i][0], calls[i + 1][0]
    due = None if service_date is None else (
        gtfs_time.instant(service_date, calls[i + 1][1]) + (delay or 0))
    a, b = STOPS.get(prev_code), STOPS.get(nxt_code)
    prog = None
    if a and b:
        total = haversine((a["lat"], a["lon"]), (b["lat"], b["lon"]))
        if total > 0:
            prog = min(max(haversine((a["lat"], a["lon"]), (lat, lon)) / total, 0.0), 1.0)
    return prev_code, nxt_code, due, prog


def next_call(trip: dict, lat: float, lon: float, now: float,
              stops: dict | None = None, service_date=_RESOLVE):
    """Which station this train is heading for, and when it is due.

    Uses the schedule for its trip: find where the train is along the trip's
    stop list (by proximity), then the first stop at or after that point whose
    scheduled time hasn't passed. Returns (prev, next, due_ts, progress).

    `stops` is the code -> {lat, lon} table the trip's calls refer to: rail
    STOPS by default; ferries pass their pier table (FERRY_GEO["stops"]).

    With service_date None (unsettled) the next stop comes from position alone
    and due_ts is None.
    """
    if service_date is _RESOLVE:
        service_date = resolve_service_date(trip, now)
    STOPS_ = STOPS if stops is None else stops
    calls = trip.get("calls") or []
    if not calls:
        return None, None, None, None

    # Index of the nearest scheduled stop to the current position.
    def dist_to(i: int) -> float:
        c = STOPS_.get(calls[i][0])
        return haversine((lat, lon), (c["lat"], c["lon"])) if c else 1e12

    near = min(range(len(calls)), key=dist_to)
    secs = None if service_date is None else service_seconds(now, service_date)

    # The next call is the first one still ahead in time; if the schedule has
    # run out (late-running trip), fall back to the stop after the nearest.
    nxt_i = None
    for i in range(len(calls) if secs is not None else 0):
        if calls[i][1] >= secs - 60:
            nxt_i = i
            break
    if nxt_i is None or nxt_i < near:
        nxt_i = min(near + 1, len(calls) - 1)
    # If the train is sitting past its nearest stop, the next one is ahead of it.
    if nxt_i == near and near + 1 < len(calls):
        nxt_i = near + 1

    prev_i = max(nxt_i - 1, 0)
    prev_code, nxt_code = calls[prev_i][0], calls[nxt_i][0]
    due = None if service_date is None else gtfs_time.instant(service_date, calls[nxt_i][1])

    a, b = STOPS_.get(prev_code), STOPS_.get(nxt_code)
    prog = None
    if a and b and prev_code != nxt_code:
        total = haversine((a["lat"], a["lon"]), (b["lat"], b["lon"]))
        done = haversine((a["lat"], a["lon"]), (lat, lon))
        if total > 0:
            prog = min(max(done / total, 0.0), 1.0)
    return prev_code, nxt_code, due, prog


async def fetch_vehicles(key: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=25) as c:
        r = await c.get(VEHICLES, headers={"Ocp-Apim-Subscription-Key": key})
        r.raise_for_status()
        body = r.json()
    resp = body.get("response") or {}
    return resp.get("entity") or []


async def fetch_both(key: str) -> tuple[list[dict], list[dict]]:
    """Vehicle positions and trip updates, concurrently.

    Trip updates carry the *predicted* arrival/departure time and delay per
    stop, which is what makes an ETA honest — the GTFS schedule alone only says
    when a train was supposed to be there.

    The two feeds are deliberately NOT fetched at the same rate. Positions move
    every few seconds and must be fresh. A `delay` does not: it is a number of
    seconds that drifts over minutes, and we apply it to a timetable time, so a
    delay up to a minute old gives an ETA that is wrong by at most that drift —
    invisible next to the 30 s granularity the UI shows. Refetching it every
    20 s spent 4,320 calls/day of a 35,000/month quota to re-learn the same
    number. Positions stay at full rate; updates are cached for UPDATES_TTL_S.
    """
    h = {"Ocp-Apim-Subscription-Key": key}
    async with httpx.AsyncClient(timeout=25) as c:
        async def get(url: str) -> list[dict]:
            try:
                r = await c.get(url, headers=h)
                r.raise_for_status()
                return (r.json().get("response") or {}).get("entity") or []
            except Exception as e:
                LOG.warning("feed %s failed: %s", url.rsplit("/", 1)[-1], e)
                return []

        now = time.time()
        fresh = _updates_cache[1] is not None and now - _updates_cache[0] < UPDATES_TTL_S
        if fresh:
            # Serve the cached updates; only pay for positions this poll.
            return await get(VEHICLES), _updates_cache[1]

        vehicles, updates = await asyncio.gather(get(VEHICLES), get(TRIPUPDATES))
        if updates:
            # Only cache a non-empty answer: caching [] would blind every ETA
            # for the whole TTL on one transient failure.
            _updates_cache[0], _updates_cache[1] = now, updates
        elif _updates_cache[1] is not None:
            # The fetch failed. Last good beats nothing, same reasoning as
            # consist_at's STALE_OK_S.
            return vehicles, _updates_cache[1]
        return vehicles, updates


def index_updates(entities: list[dict]) -> dict[str, dict]:
    """trip_id -> {"code", "t", "delay", "seq"} for the train's LAST stop event.

    Important and counter-intuitive: despite the GTFS-RT name, AT's
    `stop_time_update` is **not a forecast**. Measured against the feed header,
    its event time is always in the past (-30s to -300s) and its stop is the one
    the train has just left — the stop index equals or is one behind the stop
    nearest the vehicle's own GPS position. Treating it as "next stop" yields
    uniformly negative ETAs, which is how this was caught.

    What it IS good for is `delay`, which is live and accurate. The caller
    applies that delay to the scheduled time of the genuinely-next stop.

    Other AT shape quirks: `stop_time_update` is a single object rather than the
    spec's list, and `arrival` is often absent while `departure` is present.
    """
    out: dict[str, dict] = {}
    for e in entities:
        tu = e.get("trip_update") or {}
        tid = (tu.get("trip") or {}).get("trip_id")
        if not tid:
            continue
        stu = tu.get("stop_time_update")
        items = stu if isinstance(stu, list) else [stu] if stu else []
        best, unmatched, lost = None, False, None
        desc = tu.get("trip") or {}
        provenance = {k: desc[k] for k in ("start_date", "schedule_relationship")
                      if desc.get(k) not in (None, "", 0, "0")}
        for s in items:
            if not isinstance(s, dict):
                continue
            code = STOP_IDS.get(s.get("stop_id") or "")
            ev = s.get("departure") or s.get("arrival") or {}
            t = num(ev.get("time"))
            if t is None:
                continue
            if not code:
                # An event we cannot place. Not the same as no event: it must
                # not fall back to guessing the date from the timetable.
                unmatched = bool(STOP_IDS)
                if lost is None or t > lost[0]:
                    lost = (t, num(ev.get("delay")))
                continue
            cand = {"code": code, "t": t, "delay": num(ev.get("delay")),
                    "seq": s.get("stop_sequence")}
            if best is None or cand["t"] > best["t"]:      # latest event seen
                best = cand
        # The stop is unknown but the delay is still AT's own: keep it, or a
        # late train would be placed on the bare timetable.
        lag = lost[1] if lost else None
        if lag is None:
            lag = num(tu.get("delay"))
        # The vehicle label, when tripupdates carries one. This matters well
        # beyond delays: tripupdates knows a vehicle for roughly 2.5x as many
        # rail trips as vehiclelocations does (measured 28 vs 11), because a
        # train is assigned to its next run before it starts physically
        # reporting against it. Where both feeds had a label they agreed on it
        # in every case, so this is extra coverage, not a conflicting source.
        lab = unit_label(((tu.get("vehicle") or {}).get("label") or ""))
        if lab:
            # A trip can carry a vehicle label with NO stop_time_update event
            # (the set is assigned before it starts reporting against the run).
            # That record must still have the full shape: consumers subscript
            # p["delay"] and p["code"] directly, and a label-only dict raised
            # KeyError: 'delay', which aborted the whole poll and left the map
            # serving cached data behind an error banner.
            if best is None:
                rec = out.setdefault(tid, {"code": None, "t": None,
                                           "delay": None, "seq": None})
                rec.update(provenance, unit=lab)
                if unmatched and rec["code"] is None:
                    rec.update(unmatched=True, delay=lag)
                continue
            best["unit"] = lab
        if best:
            # trip-level delay is a useful fallback when the stop event omits it
            if best["delay"] is None:
                best["delay"] = num(tu.get("delay"))
            out[tid] = {**best, **provenance}
        elif unmatched and tid not in out:
            out[tid] = {"code": None, "t": None, "delay": lag, "seq": None,
                        "unmatched": True, **provenance}
    return out


def index_cancellations(entities: list[dict]) -> dict[str, dict]:
    """trip_id -> {"skipped": [stop codes]} for trips AT has CANCELED or part-cancelled.

    `trip.schedule_relationship` is a GTFS-RT enum we previously ignored
    entirely, which meant a cancelled service was drawn exactly like a running
    one. Measured on a live feed: 14 trips CANCELED, one of them rail
    (S-C-201). So this is not a theoretical case.

    Enum values, trip level: 0 SCHEDULED, 1 ADDED, 2 UNSCHEDULED, 3 CANCELED,
    5 REPLACEMENT. Stop level (`stop_time_update`): 0 SCHEDULED, 1 SKIPPED,
    2 NO_DATA. A trip can be running but skipping stops, which is why both
    levels are captured rather than only the trip flag.

    AT ships the enum as a STRING on some entities and an int on others (the
    same coercion trap as `bearing`/`speed`), so compare on `str()`. And
    `stop_time_update` is sometimes a bare string rather than an object, which
    crashed a first version of this probe — hence the isinstance guard.

    A cancelled trip usually has NO vehicle reporting against it, so these are
    keyed by trip_id and consumed by the departure board rather than the map
    markers: the point is to stop promising a train that is not coming.
    """
    out: dict[str, dict] = {}
    for e in entities:
        tu = e.get("trip_update") or {}
        trip = tu.get("trip") or {}
        tid = trip.get("trip_id")
        if not tid:
            continue
        rel = str(trip.get("schedule_relationship") or "")
        skipped = []
        stu = tu.get("stop_time_update")
        for s in (stu if isinstance(stu, list) else [stu] if stu else []):
            if not isinstance(s, dict):
                continue
            if str(s.get("schedule_relationship") or "") == "1":   # SKIPPED
                code = STOP_IDS.get(s.get("stop_id") or "")
                if code:
                    skipped.append(code)
        if rel == "3" or skipped:
            out[str(tid)] = {"cancelled": rel == "3", "skipped": skipped,
                             "route_id": trip.get("route_id"),
                             "start_time": trip.get("start_time"),
                             "start_date": trip.get("start_date")}
    return out


def index_ferry_updates(entities: list[dict], now: float | None = None) -> dict[str, dict]:
    """trip_id -> {"code", "t", "delay", "observed"} for FERRY trip updates.

    Separate from index_updates() because that one only knows rail stop ids
    (STOP_IDS) and silently drops every ferry stop event. Measured on AT's
    live feed (2026-12-08 22:05 NZDT): 16 ferry trip updates, and they are
    NOT the rail shape —
      - completed trips carry the ARRIVAL at their last stop, in the past,
        with a real delay (-236 s, +124 s, +331 s);
      - future trips carry their FIRST stop's departure, in the future, with
        delay 0 — that is the timetable echoed back, not a measurement;
      - CANCELED trips (schedule_relationship 3) carry delay 0, no stop event;
      - none of the 6 vessels then on the water had an update at all.
    So the rule: an event in the past (`observed`) is evidence of where the
    vessel has been and how late it was; a future event is used only when its
    delay is non-zero (an actual forecast). A future zero-delay echo and a
    cancelled trip say nothing and are dropped — reading them as "on time"
    would put a claim on the card that AT never made.
    """
    now = time.time() if now is None else now
    stop_ids = FERRY_GEO.get("stop_ids") or {}
    out: dict[str, dict] = {}
    for e in entities:
        tu = e.get("trip_update") or {}
        trip = tu.get("trip") or {}
        tid = trip.get("trip_id")
        if not tid or str(trip.get("route_id") or "") not in FERRY_ROUTE_IDS:
            continue
        if str(trip.get("schedule_relationship") or "") == "3":     # CANCELED
            continue
        stu = tu.get("stop_time_update")
        items = stu if isinstance(stu, list) else [stu] if stu else []
        observed, forecast = None, None
        for s in items:
            if not isinstance(s, dict):
                continue
            ev = s.get("departure") or s.get("arrival") or {}
            t = num(ev.get("time"))
            if t is None:
                continue
            d = num(ev.get("delay"))
            if d is None:
                d = num(tu.get("delay"))
            cand = {"code": stop_ids.get(str(s.get("stop_id") or "")), "t": t,
                    "delay": int(d) if d is not None else None}
            if t <= now:
                if observed is None or t > observed["t"]:
                    observed = {**cand, "observed": True}
            elif d:                                   # non-zero forecast only
                if forecast is None or t < forecast["t"]:
                    forecast = {**cand, "observed": False}
        best = observed or forecast
        if best:
            if trip.get("start_date"):
                best["start_date"] = trip["start_date"]
            out[str(tid)] = best
    return out


def ferry_terminal_of(pier: str | None) -> str | None:
    """Terminal (parent station) name for a pier stop_code, else the pier's
    own GTFS name. Names are passed through exactly as AT publishes them; the
    client owns shortening ("Ferry Terminal - Downtown" -> "Downtown")."""
    if not pier:
        return None
    for t in (FERRY_GEO.get("terminals") or {}).values():
        if pier in (t.get("piers") or []):
            return t.get("name") or None
    return ((FERRY_GEO.get("stops") or {}).get(pier) or {}).get("name") or None


def ferry_pier_no(pier: str | None) -> str | None:
    """Pier number from the pier's GTFS name, like rail's platform_of():
    "Downtown Ferry Terminal Pier 11" -> "11", "Waiheke Ferry Terminal 3" ->
    "3". A single-pier terminal's name has no number and gets None."""
    n = ((FERRY_GEO.get("stops") or {}).get(pier or "") or {}).get("name") or ""
    parts = n.rsplit(" ", 1)
    return parts[1] if len(parts) == 2 and parts[1].isdigit() else None


def ferry_trip_progress(tid: str, upd: dict | None, lat: float, lon: float,
                        now: float, start_date=None) -> dict:
    """Origin, terminus, next stop and ETA for one ferry, from the baked
    timetable (FERRY_GEO["trips"]) plus a trip update when AT published one.

    Returns ONLY the keys it can stand behind; anything unknown is absent:
      origin/terminus  terminal names of the trip's first/last call
      next_stop/pier   the next call, and its pier number when it has one
      from             the stop AT reported this vessel at (observed only —
                       the timetable alone cannot say a vessel has LEFT)
      eta_s            seconds to the next call
      eta_live         True when a live delay/forecast went into eta_s,
                       False when it is the bare timetable
      delay_s          AT's delay in seconds (absent unless AT gave one)
    A timetable ETA needs a settled service date; without one there is none.
    """
    out: dict = {}
    trip = (FERRY_GEO.get("trips") or {}).get(tid) or {}
    calls = trip.get("calls") or []
    if upd and upd.get("delay") is not None:
        out["delay_s"] = upd["delay"]
    if not calls:
        return out
    origin, terminus = ferry_terminal_of(calls[0][0]), ferry_terminal_of(calls[-1][0])
    if origin:
        out["origin"] = origin
    if terminus:
        out["terminus"] = terminus

    observed = upd if upd and upd.get("observed") and upd.get("code") else None
    day = resolve_service_date(
        trip, now, calendar=FERRY_GEO, event=observed,
        start_dates=(start_date, (upd or {}).get("start_date")))
    codes = [c[0] for c in calls]
    nxt_i, due, live_eta = None, None, False
    if upd and upd.get("code") in codes:
        i = codes.index(upd["code"])
        if upd.get("observed"):
            out["from"] = ferry_terminal_of(upd["code"])
            if i + 1 >= len(calls):
                return out                    # reached its terminus: no next stop
            nxt_i = i + 1
            if day is not None:
                due = gtfs_time.instant(day, calls[nxt_i][1]) + (upd.get("delay") or 0)
                live_eta = upd.get("delay") is not None
        else:                                 # non-zero forecast for this call
            nxt_i, due, live_eta = i, upd["t"], True
    else:
        _, nxt_code, due, _ = next_call(trip, lat, lon, now,
                                        stops=FERRY_GEO.get("stops") or {},
                                        service_date=day)
        if nxt_code is None:
            return out
        nxt_i = codes.index(nxt_code)
        if upd and upd.get("observed") and upd.get("delay") is not None and due:
            # AT reported a delay at a stop we cannot place on this trip
            # (no stop_id map in an older ferry_geo build): the delay itself
            # is still real, so it still corrects the timetable.
            due += upd["delay"]
            live_eta = True
    nxt = calls[nxt_i][0]
    if ferry_terminal_of(nxt):
        out["next_stop"] = ferry_terminal_of(nxt)
    if ferry_pier_no(nxt):
        out["pier"] = ferry_pier_no(nxt)
    if due:
        out["eta_s"] = int(due - now)
        out["eta_live"] = live_eta
    return out


def ferry_positions(entities: list[dict], now: float | None = None,
                    updates: dict[str, dict] | None = None) -> list[dict]:
    """Return only live, in-service ferries in a compact, independent shape.

    Vehicle labels are vessel names rather than stable fleet ids, so `id` uses
    the realtime vehicle id plus trip id. Destination is the GTFS trip's final
    scheduled stop.

    The card fields (speed, occupancy, origin/terminus, next stop, ETA,
    delay) are added ONLY when AT or the timetable actually supplies them; a
    missing source means a missing key, never a placeholder. Measured on the
    live feed 2026-12-08: every ferry vehicle carried position.speed, none
    carried occupancy_status, so occupancy is normally absent.
    `updates` is index_ferry_updates() output (trip_id -> event).
    """
    now = time.time() if now is None else now
    updates = updates or {}
    out = []
    for e in entities:
        v = e.get("vehicle") or {}
        trip = v.get("trip") or {}
        route_id = str(trip.get("route_id") or "")
        if route_id not in FERRY_ROUTE_IDS:
            continue
        pos = v.get("position") or {}
        lat, lon = num(pos.get("latitude")), num(pos.get("longitude"))
        if lat is None or lon is None:
            continue
        fix = num(v.get("timestamp")) or 0
        age = int(now - fix) if fix else None
        if age is not None and age > MAX_FIX_AGE_S:
            continue
        tid = str(trip.get("trip_id") or "")
        meta = FERRY_TRIPS.get(tid, {})
        route = FERRY_ROUTES.get(route_id, {})
        vessel = unit_label((v.get("vehicle") or {}).get("label", ""))
        vehicle_id = str((v.get("vehicle") or {}).get("id") or tid or vessel or "?")
        brg = num(pos.get("bearing"))
        row = {
            "id": f"ferry:{vehicle_id}:{tid}", "vessel": vessel or "Ferry",
            "route": meta.get("route") or route.get("name") or route_id,
            "dest": meta.get("dest"), "colour": route.get("colour", "#2a8cc8"),
            "lat": round(lat, 6), "lon": round(lon, 6),
            "bearing": round(brg, 1) if brg is not None else None,
            "fix_age_s": age, "trip_id": tid or None,
        }
        spd = num(pos.get("speed"))
        if spd is not None:
            row["speed_kmh"] = round(spd * 3.6, 1)
        occ = v.get("occupancy_status")
        if isinstance(occ, (int, float)) and not isinstance(occ, bool):
            row["occupancy"] = int(occ)
        if tid:
            row.update(ferry_trip_progress(tid, updates.get(tid), lat, lon, now,
                                           start_date=trip.get("start_date")))
        # The GTFS service date the vessel says it is running, when AT sends
        # one: lets the terminal board match a vessel to the right day's
        # sailing (trip ids repeat every service day).
        sd = str(trip.get("start_date") or "").strip()
        if len(sd) == 8 and sd.isdigit():
            row["start_date"] = sd
        out.append(row)
    return sorted(out, key=lambda f: (f["route"], f["vessel"]))


async def collect() -> dict:
    """One poll of the realtime feed -> live train list."""
    t0 = time.time()
    feed_age, feed_stale = 0.0, False
    if feed_client.enabled():
        vehicles, v_age, v_stale = await feed_client.get("vehicles")
        tripdata, t_age, t_stale = await feed_client.get("tripupdates")
        entities = (vehicles or {}).get("vehicles") or []
        pred = (tripdata or {}).get("trips") or {}
        cancels = (tripdata or {}).get("cancelled") or {}
        # The akl-feed service publishes RAIL trip updates only (its
        # process_tripupdates() keeps AMP-labelled trips), so in feed mode
        # there is no ferry delay to read and ferries get the bare timetable
        # ETA (eta_live False, no delay_s). Publishing ferry updates from the
        # feed is a separate feed-service change + redeploy.
        ferry_upd: dict[str, dict] = {}
        feed_age = max(v_age, t_age)
        feed_stale = v_stale or t_stale
    else:
        key = api_key()
        if not key:
            import live_infer                                  # keyless fallback
            d = await live_infer.collect()
            d["source"] = "departures-inference"
            return d
        entities, updates = await fetch_both(key)
        pred = index_updates(updates)
        cancels = index_cancellations(updates)
        ferry_upd = index_ferry_updates(updates)
    now = time.time()
    ferries = ferry_positions(entities, now, ferry_upd)
    trains, stale, no_trip, with_pred, oos = [], 0, 0, 0, 0
    unsettled = 0        # in-service trains shown without an ETA for want of a date

    for e in entities:
        v = e.get("vehicle") or {}
        trip = v.get("trip") or {}
        unit = unit_label((v.get("vehicle") or {}).get("label", ""))
        in_service = trip.get("route_id") in RAIL_ROUTE_IDS

        # Keep in-service rail trips AND any train unit without one: AT clears
        # `trip` for stabled stock, empty-stock moves and depot shunts, which
        # are real trains worth showing even though they carry no destination.
        if not in_service and not is_rail_unit(unit):
            continue

        pos = v.get("position") or {}
        lat, lon = num(pos.get("latitude")), num(pos.get("longitude"))
        if lat is None or lon is None:
            continue

        fix = num(v.get("timestamp")) or 0
        age = int(now - fix) if fix else None
        limit = MAX_FIX_AGE_S if in_service else OOS_MAX_FIX_AGE_S
        if age is not None and age > limit:
            stale += 1
            continue

        tid = trip.get("trip_id") or ""
        sched = TRIPS.get(tid) if in_service else None
        if in_service and not sched:
            no_trip += 1

        brg = num(pos.get("bearing"))
        spd = num(pos.get("speed"))
        occ = v.get("occupancy_status")

        if not in_service:
            # No trip means no route, no destination and no ETA. Say where it is
            # instead, and give it its own pseudo-line so it can be filtered off.
            oos += 1
            near, dist = nearest_station(lat, lon)
            trains.append({
                "id": (v.get("vehicle") or {}).get("id") or unit or f"oos-{oos}",
                "unit": unit,
                "route": OOS_ROUTE,
                "line": OOS_NAME,
                "colour": OOS_COLOUR,
                "dest": None,
                "lat": round(lat, 6), "lon": round(lon, 6),
                "bearing": round(brg, 1) if brg is not None else None,
                "speed_kmh": round(spd * 3.6, 1) if spd is not None else None,
                "occupancy": int(occ) if isinstance(occ, (int, float)) else None,
                "from": None, "to": None, "platform": None,
                "eta_s": None, "delay_s": None,
                "predicted": False, "progress": None,
                "fix_age_s": age,
                "trip_id": None,
                "geometry": "gps",
                "in_service": False,
                "near": station(near),
                "near_m": int(dist) if dist is not None else None,
                "moving": bool(spd and spd > 1.0),
            })
            continue

        route = (sched or {}).get("route") or trip["route_id"].rsplit("-", 1)[0]
        meta = ROUTES.get(route, {})

        # AT's trip update reports the stop just DEPARTED plus a live delay.
        # Use the delay against the timetable for the genuinely-next stop; fall
        # back to pure position+timetable inference when a trip has no update.
        delay = None
        p = pred.get(tid)
        prev_code = nxt_code = due = prog = None
        day = None
        if sched:
            seen = p or {}
            dates = [d for d in (trip.get("start_date"), seen.get("start_date"))
                     if str(d or "").strip()]
            # An event we cannot place is unread evidence: only a date AT names
            # outright (and the calendar confirms) outranks it.
            day = None if seen.get("unmatched") and not dates else resolve_service_date(
                sched, now,
                start_dates=dates,
                event=seen if seen.get("code") else None,
                relationship=seen.get("schedule_relationship")
                or trip.get("schedule_relationship"))
            if day is None:
                unsettled += 1
        # An event AT reported at a stop we cannot place says nothing about
        # where the train is; fall back to position, and to the timetable plus
        # AT's delay for the ETA when the date is settled. Without a delay (or a
        # date) that is not a live prediction, so it must not be marked as one.
        lag = p.get("delay") if p and p.get("unmatched") else None
        if p and p.get("unmatched") and (lag is None or day is None):
            p = None
        if p and sched and not p.get("unmatched"):
            # .get(), not ["..."]: a label-only prediction record is a normal
            # state, not an error, and one malformed entry must never take the
            # whole poll down with it.
            pdelay = p.get("delay")
            delay = int(pdelay) if pdelay is not None else None
            prev_code, nxt_code, due, prog = next_after(
                sched, p.get("code"), lat, lon, now, pdelay or 0,
                service_date=day)
            if nxt_code:
                with_pred += 1
            else:                                   # terminus: no stop after this
                prev_code = None
                due = None
        elif sched:
            # A train `lag` late is where the timetable had it `lag` ago.
            prev_code, nxt_code, due, prog = next_call(
                sched, lat, lon, now - (lag or 0), service_date=day)
            if lag is not None:
                delay = int(lag)
                if due is not None:
                    due += lag
                    with_pred += 1

        trains.append({
            "id": tid or (v.get("vehicle") or {}).get("id") or unit or "?",
            "unit": unit,
            "route": route,
            "line": meta.get("name", route),
            "colour": meta.get("colour", "#2f80ed"),
            "dest": (sched or {}).get("head") or None,
            "lat": round(lat, 6), "lon": round(lon, 6),
            "bearing": round(brg, 1) if brg is not None else None,
            "speed_kmh": round(spd * 3.6, 1) if spd is not None else None,
            "occupancy": int(occ) if isinstance(occ, (int, float)) else None,
            # prev/next are the stop just DEPARTED and the stop coming up.
            # They are NOT the origin and terminus, and must never be labelled
            # as such: a train at Penrose heading south showed "Penrose ->
            # Te Papapa", which reads as a two-stop service rather than
            # "Waitemata -> Pukekohe, currently between Penrose and Te Papapa".
            "from": station(prev_code),
            "to": station(nxt_code),
            # The genuine endpoints, straight off the trip's own schedule.
            # calls[0] is where this run started, calls[-1] where it finishes;
            # the last call is the one authoritative destination (trip_headsign
            # is operational junk — see the AT data notes).
            "origin": station((sched.get("calls") or [[None]])[0][0]) if sched else None,
            "terminus": station((sched.get("calls") or [[None]])[-1][0]) if sched else None,
            "platform": platform_of(nxt_code),
            "eta_s": int(due - now) if due else None,
            "delay_s": delay,
            "predicted": bool(p),
            "progress": round(prog, 3) if prog is not None else None,
            "fix_age_s": age,
            "trip_id": tid or None,
            "geometry": "gps",
            "in_service": True,
            # AT has flagged this trip CANCELED, or named stops it will skip.
            # A cancelled trip normally has no vehicle at all, so this rarely
            # fires on a marker — but when it does, the train must not be drawn
            # as a normal service.
            "cancelled": bool(cancels.get(tid, {}).get("cancelled")),
            "skipped_stops": [station(c) for c in cancels.get(tid, {}).get("skipped", [])],
        })

    trains.sort(key=lambda t: (not t["in_service"], t["line"], t["unit"] or ""))
    return {
        "ts": int(now),
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "poll_ms": int((time.time() - t0) * 1000),
        "source": "gtfs-realtime",
        **({"feed_age_s": round(feed_age, 1), "stale": bool(feed_stale)}
           if feed_client.enabled() else {}),
        "vehicles_in_feed": len(entities),
        "trip_updates": len(pred),
        # trip_id -> unit for EVERY trip the feeds name a vehicle for, including
        # trips whose train is not yet reporting a position. The journey planner
        # needs this: a service is "assigned" the moment AT names its unit, and
        # saying "not assigned yet" when we actually know the set is a lie we
        # can now avoid on ~2.5x as many trips.
        # Rail only. The raw map is ~920 entries because tripupdates covers the
        # whole network; 892 of those are buses and ferries this app never
        # shows, and shipping 37 KB of them to every client every 10 seconds is
        # pure waste. TRIPS is the baked rail timetable, so membership in it is
        # the exact rail test.
        "assignments": {t: p["unit"] for t, p in pred.items()
                        if p.get("unit") and t in TRIPS},
        # Cancelled / stop-skipping RAIL trips, keyed by trip_id. Same rail
        # filter and same reasoning as `assignments`: the network-wide figure is
        # dominated by buses this app never shows. The departure board is the
        # real consumer — a cancelled trip usually has no vehicle, so it would
        # otherwise sit on the board as a train that is simply never going to
        # arrive.
        "cancellations": {t: c for t, c in cancels.items() if t in TRIPS},
        "with_prediction": with_pred,
        "stale_dropped": stale,
        "unknown_trip": no_trip,
        "date_unsettled": unsettled,
        "count": len(trains),
        "in_service": len(trains) - oos,
        "out_of_service": oos,
        # Separate from trains so the existing service model, HUD and train-only
        # consumers retain their exact meaning. Only in-service GPS positions
        # are sent; each record is intentionally minimal.
        "ferries": ferries,
        "ferry_count": len(ferries),
        "trains": trains,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    d = asyncio.run(collect())
    print(json.dumps({k: v for k, v in d.items() if k != "trains"}, indent=1))
    for t in d["trains"]:
        if not t.get("in_service", True):
            print(f"  {(t.get('unit') or '-'):<10} {'not in service':<12} "
                  f"near {str(t.get('near'))[:18]:<18} {t.get('near_m')}m "
                  f"{str(t.get('speed_kmh')):>5} km/h "
                  f"{'moving' if t.get('moving') else 'stopped':<7} "
                  f"fix {t.get('fix_age_s')}s")
            continue
        dl = t.get("delay_s")
        dls = f"{dl:+d}s" if isinstance(dl, int) else "  -"
        print(f"  {(t.get('unit') or '-'):<10} {t['line'][:12]:<12} "
              f"{str(t.get('from'))[:14]:<14} -> {str(t.get('to'))[:14]:<14} "
              f"p{str(t.get('platform') or '-'):<2} "
              f"{str(t.get('speed_kmh')):>5} km/h "
              f"eta {str(t.get('eta_s')):>5}s delay {dls:>6} "
              f"{'pred' if t.get('predicted') else 'schd'} fix {t.get('fix_age_s')}s")
