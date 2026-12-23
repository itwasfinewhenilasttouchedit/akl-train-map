"""Build static rail geometry from AT's open GTFS zip (no key needed).

Outputs output/rail_geo.json:
  stops:  {stop_code: {name, lat, lon}}
  shapes: {shape_id: [[lat,lon], ...]}        (rail shapes only)
  routes: {route_short_name: {shapes: [...], colour}}
  trip_shape: {route_short_name+dir: shape_id}  (longest representative)
  stop_on_shape: {shape_id: {stop_code: cumulative_metres}}
"""
from __future__ import annotations

import csv
import io
import json
import re
import math
import os
import shutil
import sys
import zipfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter, defaultdict

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gtfs_time  # noqa: E402
import timetable_build  # noqa: E402
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "output"
OUT.mkdir(exist_ok=True)
ZIP = OUT / "gtfs.zip"
GTFS_URL = "https://gtfs.at.govt.nz/gtfs.zip"

# AT's 2026-12-02 GTFS dropped three rail lines; fail a collapsed map so the
# self-hosted pull deploy rolls back instead of shipping it.
REQUIRED_LINES = ("S-C", "E-W", "O-W")
MIN_STOPS = 80

# AT publishes the SAME schedule two ways: this keyless zip, and a keyed
# GTFS API at /gtfs/v3/* (separate from the realtime API). Verified they
# agree exactly - 1789 rail trips, identical trip_ids, and every realtime
# trip_id present in both. So the zip is correct, not second-class.
#
# What the API adds is /gtfs/v3/versions, which names the schedule currently
# in force. The zip carries the same string in feed_info.txt, so the two can
# be compared: if they diverge, this baked geometry predates a timetable
# change and trip_ids from the realtime feed will start missing. That is
# silent and nasty - the map keeps working while the planner quietly stops
# attaching set numbers.
VERSIONS_URL = "https://api.at.govt.nz/gtfs/v3/versions"

LINE_COLOUR = {"S-C": "#e4002b", "E-W": "#f5a623", "O-W": "#00a650",
               "HUIA": "#7a2f8f", "STH": "#e4002b", "WEST": "#00a650"}
# AT publishes some rail route_colors as 000000, which is invisible on a dark map
COLOUR_OVERRIDE = {"HUIA": "#c678dd"}
LINE_NAME = {"S-C": "Southern / Onehunga loop", "E-W": "Eastern / Western",
             "O-W": "Onehunga", "HUIA": "Huia"}

FERRY_COLOUR = "#2a8cc8"

# Measured against AT's 2026-12 GTFS: 18 ferry terminals, 17 ferry routes.
# Thresholds sit at roughly half that, the same margin rail's REQUIRED_LINES/
# MIN_STOPS keep against its own measured network -- enough to catch a feed
# that lost a third of the network without tripping on an ordinary schedule
# change (a wharf closed for maintenance, a seasonal route dropped).
MIN_FERRY_TERMINALS = 10
MIN_FERRY_ROUTES = 8

EMPTY_FERRY_GEO = {"terminals": {}, "stops": {}, "parent_code": {},
                   "routes": {}, "trips": {}, "shapes": {}, "rep_shape": {},
                   "stop_ids": {}}


def ferry_sanity_check(terminals: dict, ferry_routes: dict) -> list[str]:
    """Return problems that indicate a collapsed ferry feed."""
    problems = []
    if len(ferry_routes) < MIN_FERRY_ROUTES:
        problems.append(f"only {len(ferry_routes)} ferry routes (minimum {MIN_FERRY_ROUTES})")
    if len(terminals) < MIN_FERRY_TERMINALS:
        problems.append(f"only {len(terminals)} ferry terminals (minimum {MIN_FERRY_TERMINALS})")
    return problems


_CAL_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday",
             "saturday", "sunday")


def _gtfs_ymd(s):
    """Strict GTFS YYYYMMDD -> date, else None (never a guessed date)."""
    from datetime import date as _date
    s = (s or "").strip() if isinstance(s, str) else ""
    if not re.fullmatch(r"\d{8}", s):
        return None
    try:
        return _date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


_CAL_COLUMNS = {
    "calendar.txt": ("service_id",) + _CAL_DAYS + ("start_date", "end_date"),
    "calendar_dates.txt": ("service_id", "date", "exception_type"),
}


class GtfsTable(list):
    """One GTFS file's rows (csv.DictReader-shaped dicts) PLUS its header
    exactly as written, duplicates and all, and any read error.

    csv.DictReader throws the header away: a duplicated column silently
    keeps the LAST value under one key, and a header-only file is just []
    whatever its header said. Neither can be validated from the dicts alone
    (review t_27f4e5d5), so calendar files are read through this instead.
    `header` is None only when the file has no header line at all, or could
    not be read (`error` says why)."""

    def __init__(self, rows=(), header=None, error=None, lines=None,
                 terminated=True):
        super().__init__(rows)
        self.header = header
        self.error = error
        self.lines = lines or []          # physical line of each row, for messages
        # False when the file's last record has no line ending: together
        # with a malformed last record that is what a truncated file looks
        # like (ferry_calendar_problems).
        self.terminated = terminated


# Characters no GTFS calendar / calendar_dates / feed_info value can contain.
# After a strict parse, any of them inside a field means the CSV framing is
# broken: a stray quote that a later quote "closed" swallows every physical
# record in between into one field (line breaks inside the value), and a
# quote inside an unquoted field is accepted literally by every csv dialect.
_CSV_FRAMING_CHARS = ("\r", "\n", '"', "\x00")


def read_gtfs_table(text) -> GtfsTable:
    """Parse one GTFS CSV text stream into a GtfsTable, STRICTLY.

    Rows are built exactly as csv.DictReader builds them (restkey None for
    extra fields, None for missing ones, blank lines skipped, last value wins
    for a duplicated name), so every existing consumer sees the same dicts;
    the header is kept alongside for validation.

    The CSV grammar is enforced, not repaired (review t_40b2cbdf). Python's
    default csv reader is permissive: an UNCLOSED quote silently consumes
    every following physical record into one field and returns a table
    with no error -- on the real AT feed one inserted quote dropped the
    exceptions of other services and changed 522 ferry boards still marked
    "ok". So:

      * strict=True: an unclosed quote at end of data, or text after a
        closing quote ('"1"x'), is a csv.Error;
      * any header name or value containing a line break, a quote or NUL
        is a framing error (a stray quote "closed" by a later stray quote,
        or a literal quote inside an unquoted field) -- no calendar value
        can legitimately contain one;
      * undecodable bytes, and a damaged zip member (CRC / truncated
        deflate stream), are read errors.

    Any of these comes back as an EMPTY table with `error` set -- never as
    a partial table that looks complete. Quoted fields that follow the
    grammar ('"X","20270908","2"') are fine."""
    import zlib
    try:
        data = text.read()
        terminated = data.endswith(("\n", "\r")) or not data.strip("\r\n")
        reader = csv.reader(io.StringIO(data, newline=""), strict=True)
        header = next(reader, None)
        rows, lines = [], []
        for raw in reader:
            if not raw:
                continue
            d = dict(zip(header, raw))
            if len(raw) > len(header):
                d[None] = raw[len(header):]
            elif len(raw) < len(header):
                for k in header[len(raw):]:
                    d.setdefault(k, None)
            rows.append(d)
            lines.append(reader.line_num)
            bad = [c for c in _CSV_FRAMING_CHARS if any(c in v for v in raw)]
            if bad:
                raise csv.Error(f"record ending on line {reader.line_num}: a field contains "
                                f"{', '.join(repr(c) for c in bad)} (broken quoting "
                                "swallows the records around it)")
        bad = [c for c in _CSV_FRAMING_CHARS if any(c in v for v in (header or ()))]
        if bad:
            raise csv.Error(f"header contains {', '.join(repr(c) for c in bad)} "
                            "(broken quoting)")
    except (csv.Error, UnicodeError, ValueError, EOFError, OSError,
            zipfile.BadZipFile, zlib.error) as exc:
        return GtfsTable(error=f"{type(exc).__name__}: {exc}")
    return GtfsTable(rows, header=header, lines=lines, terminated=terminated)


def zip_table_reader(z: zipfile.ZipFile):
    """table(name) -> GtfsTable for one file in the GTFS zip; KeyError when
    the zip has no such file (as zipfile itself raises)."""
    def table(name):
        with z.open(name) as f:
            return read_gtfs_table(io.TextIOWrapper(f, "utf-8-sig", newline=""))
    return table


def _cal_row_values_ok(name: str, r: dict) -> bool:
    """Every typed field of one calendar row parses (GTFS value formats)."""
    if name == "calendar_dates.txt":
        return bool(_gtfs_ymd(r.get("date"))) and \
            (r.get("exception_type") or "").strip() in ("1", "2")
    s0, s1 = _gtfs_ymd(r.get("start_date")), _gtfs_ymd(r.get("end_date"))
    return bool(s0 and s1 and s0 <= s1) and \
        all((r.get(d) or "").strip() in ("0", "1") for d in _CAL_DAYS)


def ferry_calendar_problems(calendar: list[dict] | None,
                            calendar_dates: list[dict] | None,
                            service_ids: set[str] | None = None) -> list[str]:
    """Problems in a PRESENT calendar file that make it untrustworthy as a
    whole, so no service's dates can be trusted (reviews t_8cd0d630 finding
    1 and t_27f4e5d5). Any problem -> every ferry board says
    unavailable / "calendar-invalid"; nothing is built from the rows that
    happened to parse.

    Checked per file, in order:

    1. Readability: undecodable bytes, a damaged zip member, or ANY breach
       of the CSV grammar under a strict parse -- an unclosed quote, text
       after a closing quote, a line break / quote / NUL inside a field
       (GtfsTable.error, see read_gtfs_table). A framing error can swallow
       the records of OTHER services, so it invalidates the whole file,
       never just the service it happens to name (review t_40b2cbdf).
    2. Header (when the header is known, i.e. a GtfsTable): no header line
       at all; any column name that appears more than once (csv.DictReader
       would silently keep the LAST value -- with a second exception_type
       column, removals became additions on 520 real windows still marked
       "ok"); any required column missing. Checked even when the file has
       no records: a header-only file is a valid empty calendar ONLY if its
       header is valid (a broken header-only export dropped every exception
       on 627 real windows still marked "ok").
    3. Rows that cannot be attributed to a service: a required field
       missing (short row, renamed column), a row with MORE fields than the
       header (columns shifted), a blank service_id, or a service_id with
       surrounding whitespace (it would silently match no trip).
    4. With `service_ids` (the ferry services being baked): a row of some
       OTHER service whose dates/flags/exception_type do not parse. Its
       service_id cannot be trusted either -- that is what a header whose
       columns are in the wrong order looks like (service_id holding dates)
       -- so its exception may really belong to a ferry service. A
       malformed row that DOES name a ferry service only taints that one
       service (ferry_service_dates -> service_unknown). Without
       `service_ids` (the timetable build), values are not checked here.
    5. Truncation: a GtfsTable whose last record has no line ending AND
       does not parse as a calendar row (cut mid-record) -- whatever
       followed it is lost, so the whole file is untrustworthy.

    Header names are matched exactly, as GTFS defines them: " service_id"
    or "Service_ID" is a missing column, not a near miss. Extra unknown
    columns (named once) are allowed, as GTFS allows them.

    An ABSENT file (None) is not a problem here: GTFS allows either file
    alone, and both-missing is handled by ferry_service_dates() as "no
    calendar". A file with a valid header and no records is a valid empty
    calendar. Plain lists of dicts (no header known) get checks 3-4 only.
    """
    problems = []
    for name, rows in (("calendar.txt", calendar), ("calendar_dates.txt", calendar_dates)):
        if rows is None:
            continue
        need = _CAL_COLUMNS[name]
        if getattr(rows, "error", None):
            problems.append(f"{name}: could not be read ({rows.error})")
            continue
        if isinstance(rows, GtfsTable):
            header = rows.header
            if not header:
                problems.append(f"{name}: no header row")
                continue
            counts = Counter(header)
            dup = [k for k in counts if counts[k] > 1]
            missing = [k for k in need if k not in counts]
            if dup or missing:
                why = []
                if dup:
                    why.append("duplicate column(s) " + ", ".join(repr(k) for k in dup))
                if missing:
                    why.append("missing required column(s) " + ", ".join(missing))
                problems.append(f"{name}: invalid header: " + "; ".join(why))
                continue
        lines = getattr(rows, "lines", None) or []
        bad_rows, first = 0, None
        for i, r in enumerate(rows):
            why = None
            if not isinstance(r, dict):
                why = "row is not a record"
            else:
                missing = [k for k in need if not isinstance(r.get(k), str)]
                sid = r.get("service_id")
                if missing:
                    why = "missing " + ", ".join(missing)
                elif r.get(None):
                    why = "more fields than the header"
                elif not sid.strip():
                    why = "blank service_id"
                elif sid != sid.strip():
                    why = "service_id has surrounding whitespace"
                elif service_ids is not None and sid not in service_ids \
                        and not _cal_row_values_ok(name, r):
                    why = "malformed values in a row of no ferry service (columns out of order?)"
            if why:
                bad_rows += 1
                if first is None:
                    # Physical line when known, else 1-based after the header.
                    first = f"row {lines[i] if i < len(lines) else i + 2}: {why}"
        if bad_rows:
            problems.append(f"{name}: {bad_rows} unattributable row(s); first {first}")
        elif isinstance(rows, GtfsTable) and rows and not rows.terminated \
                and not _cal_row_values_ok(name, rows[-1]):
            # A malformed LAST record with no line ending is what a file
            # cut short looks like (review t_40b2cbdf): records after it
            # are lost, whichever service they belonged to, so this is not
            # a fault of the one service it names.
            problems.append(f"{name}: last record is malformed and unterminated "
                            "(file truncated?)")
    return problems


def ferry_service_dates(service_ids: set[str], calendar: list[dict],
                        calendar_dates: list[dict], feed_info: dict | None = None
                        ) -> tuple[dict[str, list[str]], list[str] | None, list[str]]:
    """Exact running dates per ferry service_id, the window they cover, and
    the service_ids whose calendar could NOT be verified.

    Straight GTFS semantics: calendar.txt weekday flags between start_date and
    end_date, then calendar_dates.txt exception_type 1 adds / 2 removes that
    date. Returns ({service_id: [ISO dates]}, [first ISO, last ISO], unknown)
    where the window is feed_info's feed_start/end_date when present, else the
    span of the calendar rows. Outside the window nothing is known, and the
    board says so instead of guessing (journey.ferry_board).

    `unknown` (review t_e1046cd2 finding 1): a service with NO row in either
    file, or with a malformed row (bad date, weekday flag not 0/1, unknown
    exception_type, conflicting duplicates), or with removals but no base
    calendar.txt row, has no evidence either way. It
    is never given an empty date list -- that would read as "does not run",
    i.e. a missing or broken calendar would masquerade as no service. The
    board reports such a sailing as unverifiable instead. When NO service has
    evidence (both files missing/empty), there is no window at all and the
    board says the build has no calendar, even if feed_info has dates.
    A calendar_dates-only feed (valid GTFS) is fully supported.

    WHY this is baked rather than derived from timetables.json: the timetable
    grids are per-route SUMMARIES (a modal week plus named exceptions, some of
    them "other"), not per-trip calendars, so they cannot decide whether one
    particular trip runs on one particular date (review t_35579c71).
    """
    from datetime import date as _date, timedelta as _td
    ymd = _gtfs_ymd

    if ferry_calendar_problems(calendar, calendar_dates, set(service_ids)):
        # Unattributable rows could belong to any service: none is known.
        return {}, None, sorted(service_ids)
    bad: set[str] = set()
    cal: dict[str, dict] = {}
    for c in calendar:
        sid = c.get("service_id")
        if sid not in service_ids:
            continue
        s0, s1 = ymd(c.get("start_date")), ymd(c.get("end_date"))
        flags = [(c.get(d) or "").strip() if isinstance(c.get(d), str) else None
                 for d in _CAL_DAYS]
        if (not s0 or not s1 or s1 < s0 or any(f not in ("0", "1") for f in flags)
                or sid in cal):
            bad.add(sid)          # malformed, or two rows for one service
            continue
        cal[sid] = c
    exc: dict[str, dict[_date, str]] = defaultdict(dict)
    for r in calendar_dates:
        sid = r.get("service_id")
        if sid not in service_ids:
            continue
        d = ymd(r.get("date"))
        e = (r.get("exception_type") or "").strip() if isinstance(r.get("exception_type"), str) else ""
        if not d or e not in ("1", "2") or exc[sid].get(d, e) != e:
            bad.add(sid)
            continue
        exc[sid][d] = e
    known = {sid for sid in service_ids if (sid in cal or exc.get(sid)) and sid not in bad}
    # A removal (exception_type 2) only means something against a base
    # calendar.txt row. A service with removals but no calendar row has lost
    # its base calendar (calendar.txt missing or its row dropped), so its
    # normal days are unknown -- NOT "runs only on its added dates".
    known -= {sid for sid in known if sid not in cal and "2" in exc.get(sid, {}).values()}
    unknown = sorted(set(service_ids) - known)
    if not known:
        return {}, None, unknown
    info = feed_info or {}
    lo = ymd(info.get("feed_start_date"))
    hi = ymd(info.get("feed_end_date"))
    spans = [ymd(cal[s].get("start_date")) for s in known if s in cal] + \
        [d for s in known for d in exc.get(s, {})]
    ends = [ymd(cal[s].get("end_date")) for s in known if s in cal] + \
        [d for s in known for d in exc.get(s, {})]
    if not (lo and hi):
        lo = min((d for d in spans if d), default=None)
        hi = max((d for d in ends if d), default=None)
    if not lo or not hi or hi < lo:
        return {}, None, unknown
    days = _CAL_DAYS
    out: dict[str, list[str]] = {}
    for sid in sorted(known):
        c = cal.get(sid) or {}
        s0, s1 = ymd(c.get("start_date", "")), ymd(c.get("end_date", ""))
        run = []
        d = lo
        while d <= hi:
            e = exc.get(sid, {}).get(d)
            if e == "1":
                on = True
            elif e == "2":
                on = False
            else:
                on = bool(s0 and s1 and s0 <= d <= s1
                          and (c.get(days[d.weekday()]) or "").strip() == "1")
            if on:
                run.append(d.isoformat())
            d += _td(days=1)
        out[sid] = run
    return out, [lo.isoformat(), hi.isoformat()], unknown


def read_ferry_calendar(rows) -> tuple[list[dict] | None, list[dict] | None, dict]:
    """(calendar rows, calendar_dates rows, feed_info row) for the ferry bake.

    `rows(name)` returns one GTFS file's rows -- a GtfsTable (main() passes
    zip_table_reader, so the header survives for validation: review
    t_27f4e5d5) or any iterable of dicts -- and raises KeyError when the zip
    has no such file. A MISSING calendar file comes back as None, not []
    (review t_e1046cd2 finding 1), so build_ferry_geo can tell "no calendar
    evidence" from "a calendar that says no service"."""
    def read(name):
        try:
            r = rows(name)
            return r if isinstance(r, GtfsTable) else list(r)
        except KeyError:
            return None
    info = read("feed_info.txt")
    return read("calendar.txt"), read("calendar_dates.txt"), (info[0] if info else {})


def bake_ferry_geo(z, rows, routes: dict, ferry_trips: list[dict], stops_all: dict,
                   shapes_rows) -> dict:
    """main()'s ferry bake from the GTFS zip `z` (anything with zipfile's
    open(name)). Calendar files are read through zip_table_reader so their
    header survives to be validated (review t_27f4e5d5); everything else
    through `rows`, as before."""
    cal, cal_dates, info = read_ferry_calendar(zip_table_reader(z))
    return build_ferry_geo(routes, ferry_trips, rows("stop_times.txt"), stops_all,
                           shapes_rows, calendar=cal, calendar_dates=cal_dates,
                           feed_info=info)


def build_ferry_geo(routes: dict, ferry_trips: list[dict], stop_times_rows,
                    stops_all: dict, shapes_rows, calendar: list[dict] | None = None,
                    calendar_dates: list[dict] | None = None,
                    feed_info: dict | None = None) -> dict:
    """Ferry terminals, piers, per-trip schedules and route shapes.

    Each trip also carries its GTFS `service` id and `nopick` (indices into
    `calls` where stop_times.pickup_type is 1: drop-off only, nobody may board
    there). With `calendar`/`calendar_dates`, the payload carries
    `service_dates` and `calendar_window` (see ferry_service_dates), which the
    departure board needs to list only sailings that actually run that day.
    Without them those keys are absent and the board reports itself
    unavailable rather than guess.

    `ferry_trips` is trips.txt rows already filtered to ferry route_ids.
    `stop_times_rows` and `shapes_rows` are the FULL stop_times.txt/shapes.txt
    rows (any iterable of dict rows, consumed once) -- filtered to ferry trips
    in here, same pattern as the rail block above.

    PARENT/CHILD MODELLING
    -----------------------
    Unlike rail (grouped by stripping a trailing platform number off the stop
    name -- GTFS carries no location_type hierarchy for it), AT's ferry stops
    use the real thing: every ferry stop measured (29 of them) is a
    location_type-0 child with `parent_station` set, resolving to one of 18
    location_type-1 terminal stops, each with its own stop_code and
    coordinates. So terminals are grouped by `parent_station`, not by name.
    A pier whose parent cannot be resolved (missing from stops.txt, or itself
    lacking a stop_code) becomes its own single-pier terminal rather than
    being dropped -- a schema change upstream degrades this, it does not
    crash it.
    """
    ferry_trip_ids = {t["trip_id"] for t in ferry_trips}
    trip_route = {t["trip_id"]: t["route_id"] for t in ferry_trips}
    trip_dir = {t["trip_id"]: t.get("direction_id", "0") for t in ferry_trips}
    trip_shape = {t["trip_id"]: t.get("shape_id") or "" for t in ferry_trips}
    trip_service = {t["trip_id"]: t.get("service_id") or "" for t in ferry_trips}

    def hms(s: str) -> int | None:
        try:
            h, m, sec = s.split(":")
            return int(h) * 3600 + int(m) * 60 + int(sec)
        except Exception:
            return None

    trip_times: dict[str, list[tuple[int, str, int, str]]] = defaultdict(list)
    pier_ids: set[str] = set()
    for st in stop_times_rows:
        tid = st["trip_id"]
        if tid not in ferry_trip_ids:
            continue
        pier_ids.add(st["stop_id"])
        t = hms(st.get("departure_time") or st.get("arrival_time") or "")
        if t is not None:
            trip_times[tid].append((int(st["stop_sequence"]), st["stop_id"], t,
                                    (st.get("pickup_type") or "").strip()))

    pier_code: dict[str, str] = {}      # stop_id -> stop_code
    terminals: dict[str, dict] = {}
    stops: dict[str, dict] = {}
    for sid in pier_ids:
        s = stops_all.get(sid)
        if not s or not s.get("stop_code"):
            continue
        code = s["stop_code"]
        pier_code[sid] = code
        stops[code] = {"name": s["stop_name"], "lat": float(s["stop_lat"]),
                       "lon": float(s["stop_lon"])}
        pid = (s.get("parent_station") or "").strip()
        parent = stops_all.get(pid)
        if parent and parent.get("stop_code"):
            tcode = parent["stop_code"]
            tname, tlat, tlon = (parent["stop_name"], float(parent["stop_lat"]),
                                 float(parent["stop_lon"]))
        else:
            tcode, tname = code, s["stop_name"]
            tlat, tlon = float(s["stop_lat"]), float(s["stop_lon"])
        term = terminals.setdefault(tcode, {"name": tname, "lat": tlat,
                                            "lon": tlon, "piers": []})
        if code not in term["piers"]:
            term["piers"].append(code)

    # Terminal display name -> terminal stop_code, for the departures board --
    # same role as rail's `parent_code`, keyed by name since terminal names
    # are already unique (measured: 18 distinct names, no collisions).
    parent_code = {t["name"]: tcode for tcode, t in terminals.items()}

    trips_rt: dict[str, dict] = {}
    for tid in ferry_trip_ids:
        seq = [x for x in sorted(trip_times.get(tid, [])) if x[1] in pier_code]
        calls = [[pier_code[sid], secs] for _, sid, secs, _p in seq]
        if not calls:
            continue
        rid = trip_route.get(tid, "")
        r = routes.get(rid, {})
        short = r.get("route_short_name") or r.get("route_long_name") or rid
        trips_rt[tid] = {
            "route": short,
            "dir": trip_dir.get(tid, "0"),
            "shape": trip_shape.get(tid) or "",
            "dest": stops.get(calls[-1][0], {}).get("name") or "",
            "calls": calls,
            "service": trip_service.get(tid, ""),
        }
        nopick = [i for i, x in enumerate(seq) if x[3] == "1"]
        if nopick:
            trips_rt[tid]["nopick"] = nopick

    ferry_shape_ids = {sh for sh in trip_shape.values() if sh}
    pts: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    for sh in shapes_rows:
        sid = sh["shape_id"]
        if sid in ferry_shape_ids:
            pts[sid].append((int(sh["shape_pt_sequence"]),
                             float(sh["shape_pt_lat"]), float(sh["shape_pt_lon"])))
    shapes = {sid: [[la, lo] for _, la, lo in sorted(v)] for sid, v in pts.items()}

    route_meta = {}
    for rid in {t["route_id"] for t in ferry_trips}:
        r = routes.get(rid, {})
        short = r.get("route_short_name") or r.get("route_long_name") or rid
        route_meta[short] = {"name": short, "colour": FERRY_COLOUR}

    # Representative shape per (route, direction): longest wins, same rule
    # the rail block uses for `rep_shape`.
    rep: dict[str, str] = {}
    for tid in ferry_trip_ids:
        rid = trip_route.get(tid, "")
        r = routes.get(rid, {})
        short = r.get("route_short_name") or r.get("route_long_name") or rid
        key = f"{short}|{trip_dir.get(tid, '0')}"
        sh = trip_shape.get(tid)
        if not sh or sh not in shapes:
            continue
        if key not in rep or len(shapes[sh]) > len(shapes[rep[key]]):
            rep[key] = sh

    # `stop_ids` maps the realtime feed's GTFS stop_id ("9702-e5f42777") to
    # the pier stop_code ("9702") that `stops`/`trips` are keyed by, so a
    # ferry trip update can be placed on its trip (live.index_ferry_updates).
    # Same role as rail's top-level `stop_ids`. Server copy only.
    out = {"terminals": terminals, "stops": stops, "parent_code": parent_code,
           "routes": route_meta, "trips": trips_rt, "shapes": shapes,
           "rep_shape": rep, "stop_ids": pier_code}
    if calendar is not None or calendar_dates is not None:
        problems = ferry_calendar_problems(
            calendar, calendar_dates, {tr.get("service") or "" for tr in trips_rt.values()})
        if problems:
            # A PRESENT calendar file whose rows cannot be attributed to a
            # service (review t_8cd0d630 finding 1). No service_dates /
            # calendar_window are baked, and `calendar_problems` tells the
            # board to say the calendar is unreadable -- never a board
            # built from whichever rows happened to parse.
            for p in problems:
                print(f"FERRY CALENDAR INVALID: {p}", file=sys.stderr)
            out["calendar_problems"] = problems
            return out
        # Every trip's service, INCLUDING a blank one: a trip with no
        # service_id has no calendar evidence and must be reported as
        # unverifiable, not silently treated as never running.
        sdates, window, unknown = ferry_service_dates(
            {tr.get("service") or "" for tr in trips_rt.values()},
            calendar or [], calendar_dates or [], feed_info)
        if window:
            out["service_dates"] = sdates
            out["calendar_window"] = window
            # Always present alongside the window: its presence marks a bake
            # that tracks unverifiable services (journey.ferry_board refuses
            # a calendar without it, e.g. a last-good file from an older
            # build that gave such services an empty, "never runs", list).
            out["service_unknown"] = unknown
    return out


def rail_calendar(z, rows, service_ids: set[str]) -> dict:
    """Running dates of the rail services, so a realtime trip_id can be tied to
    a service date (gtfs_time.runs_on). Same GTFS rules and keys as the ferry
    payload."""
    cal, cal_dates, info = read_ferry_calendar(zip_table_reader(z))
    if cal is None and cal_dates is None:
        return {}
    problems = ferry_calendar_problems(cal, cal_dates, service_ids)
    if problems:
        for p in problems:
            print(f"RAIL CALENDAR INVALID: {p}", file=sys.stderr)
        return {"calendar_problems": problems}
    sdates, window, unknown = ferry_service_dates(service_ids, cal or [], cal_dates or [], info)
    if not window:
        return {}
    return {"service_dates": sdates, "calendar_window": window,
            "service_unknown": unknown}


def sanity_check(route_meta: dict, web_stops: dict) -> list[str]:
    """Return problems that indicate a collapsed rail map."""
    problems = [f"missing required rail line {line}" for line in REQUIRED_LINES
                if line not in route_meta]
    if len(web_stops) < MIN_STOPS:
        problems.append(f"only {len(web_stops)} rail stops (minimum {MIN_STOPS})")
    return problems


def keep_last_good(problems: list[str], version: str) -> bool:
    """Restore validated geometry from the previous image, if available."""
    fallback_dir = Path(os.environ.get("GEO_LASTGOOD_DIR") or ROOT / "lastgood")
    server = fallback_dir / "rail_geo.json"
    web = fallback_dir / "rail_geo.web.json"
    try:
        server_data = json.loads(server.read_text())
        web_data = json.loads(web.read_text())
        if not isinstance(server_data, dict) or not isinstance(web_data, dict):
            raise ValueError("fallback files must contain JSON objects")
        if not isinstance(web_data.get("routes"), dict) or not isinstance(web_data.get("stops"), dict):
            raise ValueError("web fallback lacks routes/stops dictionaries")
        web_problems = sanity_check(web_data["routes"], web_data["stops"])
        if web_problems:
            raise ValueError("web fallback failed sanity check: " + "; ".join(web_problems))
        if server.stat().st_size <= 1_000_000:
            raise ValueError("server fallback is not larger than 1 MB")
        if isinstance(server_data.get("routes"), dict) and isinstance(server_data.get("stops"), dict):
            server_problems = sanity_check(server_data["routes"], server_data["stops"])
            if server_problems:
                raise ValueError("server fallback failed sanity check: " + "; ".join(server_problems))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"GTFS SANITY FAIL: invalid last-good geometry ({exc})", file=sys.stderr)
        return False

    OUT.mkdir(exist_ok=True)
    shutil.copyfile(server, OUT / "rail_geo.json")
    shutil.copyfile(web, ROOT / "web" / "rail_geo.json")
    payload = {"fallback": True, "problems": problems,
               "rejected_feed_version": version,
               "at": datetime.now(timezone.utc).isoformat()}
    (OUT / "geo_fallback.json").write_text(json.dumps(payload))
    print(f"WARNING: keeping last good rail geometry from {fallback_dir}; map will not reflect this GTFS release",
          file=sys.stderr)
    return True


# Ferry's server payload is naturally much smaller than rail's (29 piers, 42
# shapes vs rail's ~190 stops and full-network shapes), so the "not
# truncated" floor is scaled down from rail's 1 MB rather than reused as-is --
# reusing it would fail every valid ferry build.
FERRY_SERVER_MIN_BYTES = 2_000


def keep_last_good_ferry(problems: list[str], version: str) -> bool:
    """Restore validated ferry geometry from the previous image, if available.

    Same shape as keep_last_good() above, but failure here must never stop
    the build: ferries are the off-by-default, server-and-client-optional
    layer, and losing them for one build is a degraded feature, not a
    degraded site. The caller falls back to an empty ferry layer rather than
    SystemExit when this returns False.
    """
    fallback_dir = Path(os.environ.get("GEO_LASTGOOD_DIR") or ROOT / "lastgood")
    server = fallback_dir / "ferry_geo.json"
    web = fallback_dir / "ferry_geo.web.json"
    try:
        server_data = json.loads(server.read_text())
        web_data = json.loads(web.read_text())
        if not isinstance(server_data, dict) or not isinstance(web_data, dict):
            raise ValueError("fallback files must contain JSON objects")
        if not isinstance(web_data.get("routes"), dict) or not isinstance(web_data.get("terminals"), dict):
            raise ValueError("web fallback lacks routes/terminals dictionaries")
        web_problems = ferry_sanity_check(web_data["terminals"], web_data["routes"])
        if web_problems:
            raise ValueError("web fallback failed sanity check: " + "; ".join(web_problems))
        if server.stat().st_size <= FERRY_SERVER_MIN_BYTES:
            raise ValueError("server fallback is not larger than "
                             f"{FERRY_SERVER_MIN_BYTES} bytes")
        if isinstance(server_data.get("routes"), dict) and isinstance(server_data.get("terminals"), dict):
            server_problems = ferry_sanity_check(server_data["terminals"], server_data["routes"])
            if server_problems:
                raise ValueError("server fallback failed sanity check: " + "; ".join(server_problems))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"FERRY GTFS SANITY FAIL: invalid last-good geometry ({exc})", file=sys.stderr)
        return False

    OUT.mkdir(exist_ok=True)
    shutil.copyfile(server, OUT / "ferry_geo.json")
    shutil.copyfile(web, ROOT / "web" / "ferry_geo.json")
    payload = {"fallback": True, "problems": problems,
               "rejected_feed_version": version,
               "at": datetime.now(timezone.utc).isoformat()}
    (OUT / "ferry_geo_fallback.json").write_text(json.dumps(payload))
    print(f"WARNING: keeping last good ferry geometry from {fallback_dir}; ferry layer will not reflect this GTFS release",
          file=sys.stderr)
    return True


def keep_last_good_timetables(problems: list[str], version: str) -> bool:
    """Restore validated timetables from the previous image, if available.

    Same contract as keep_last_good_ferry(): never stops the build. The
    timetable pages are additive; without a valid file they say the
    timetable is unavailable rather than showing anything wrong.
    """
    fallback_dir = Path(os.environ.get("GEO_LASTGOOD_DIR") or ROOT / "lastgood")
    src = fallback_dir / "timetables.json"
    try:
        data = json.loads(src.read_text())
        if not isinstance(data, dict):
            raise ValueError("fallback must contain a JSON object")
        bad = timetable_build.sanity_problems(data)
        if bad:
            raise ValueError("fallback failed sanity check: " + "; ".join(bad))
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(f"TIMETABLE SANITY FAIL: invalid last-good timetables ({exc})", file=sys.stderr)
        return False
    OUT.mkdir(exist_ok=True)
    shutil.copyfile(src, OUT / "timetables.json")
    (OUT / "timetables_fallback.json").write_text(json.dumps(
        {"fallback": True, "problems": problems, "rejected_feed_version": version,
         "at": datetime.now(timezone.utc).isoformat()}))
    print(f"WARNING: keeping last good timetables from {fallback_dir}", file=sys.stderr)
    return True


def write_timetables(z: zipfile.ZipFile, rows, routes: dict) -> None:
    """Build output/timetables.json; on a bad feed keep the last good one."""
    import time as _time
    from zoneinfo import ZoneInfo
    t0 = _time.monotonic()
    version = feed_version(z) or "unknown"
    try:
        info = next(iter(rows("feed_info.txt")), {})
    except KeyError:
        info = {}
    # Calendars through zip_table_reader so their headers can be validated:
    # a duplicated / missing column or a broken header-only file would
    # otherwise reshape every timetable grid from the wrong service dates
    # (review t_27f4e5d5). Such a feed keeps the last good timetables.
    table = zip_table_reader(z)
    try:
        cal_dates = table("calendar_dates.txt")
    except KeyError:
        cal_dates = []
    try:
        calendar = table("calendar.txt")
    except KeyError:
        calendar = []
    cal_problems = ferry_calendar_problems(calendar, cal_dates)
    rids = {rid for rid, r in routes.items() if r.get("route_type") in ("2", "4")}
    trips = [t for t in rows("trips.txt") if t["route_id"] in rids]
    stops_all = {s["stop_id"]: s for s in rows("stops.txt")}
    agencies = {a.get("agency_id", ""): a for a in rows("agency.txt")}
    # GTFS service days are Auckland days; the build host may be UTC.
    today = gtfs_time.now().date()
    try:
        tt = timetable_build.build_timetables(
            routes=routes, trips=trips, stop_times=rows("stop_times.txt"),
            stops_all=stops_all, calendar=calendar, calendar_dates=cal_dates,
            feed_info=info, agencies=agencies, today=today)
        problems = timetable_build.sanity_problems(tt)
    except Exception as exc:          # a crash here must not cost the map
        import traceback
        traceback.print_exc()
        tt, problems = {}, [f"timetable build crashed: {type(exc).__name__}: {exc}"]
    problems = [f"calendar invalid: {p}" for p in cal_problems] + problems
    if problems:
        for p in problems:
            print(f"TIMETABLE SANITY FAIL: {p}", file=sys.stderr)
        if not keep_last_good_timetables(problems, version):
            print("no valid last-good timetables; timetable pages will say "
                  "the timetable is unavailable", file=sys.stderr)
            (OUT / "timetables.json").unlink(missing_ok=True)
        return
    p = OUT / "timetables.json"
    p.write_text(json.dumps(tt, separators=(",", ":")))
    (OUT / "timetables_fallback.json").unlink(missing_ok=True)
    print("wrote", p, p.stat().st_size, "bytes,",
          len(tt["rail"]), "rail lines,", len(tt["ferry"]), "ferry routes,",
          f"{_time.monotonic() - t0:.1f}s")


def download() -> None:
    if ZIP.exists() and ZIP.stat().st_size > 1_000_000:
        return
    print("downloading", GTFS_URL)
    with urllib.request.urlopen(GTFS_URL, timeout=600) as r:
        ZIP.write_bytes(r.read())


def simplify(poly: list, tol_m: float = 25.0) -> list:
    """Representative polyline, thinned for the browser copy."""
    out = [poly[0]]
    for pt in poly[1:-1]:
        if haversine(out[-1], pt) >= tol_m:
            out.append(pt)
    out.append(poly[-1])
    return [[round(a, 5), round(b, 5)] for a, b in out]


def haversine(a, b) -> float:
    (la1, lo1), (la2, lo2) = a, b
    p = math.pi / 180
    dla, dlo = (la2 - la1) * p, (lo2 - lo1) * p
    h = math.sin(dla / 2) ** 2 + math.cos(la1 * p) * math.cos(la2 * p) * math.sin(dlo / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def feed_version(z: zipfile.ZipFile) -> str:
    """The schedule version baked into this zip, or '' if absent."""
    try:
        with z.open("feed_info.txt") as f:
            for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
                return (r.get("feed_version") or "").strip()
    except KeyError:
        pass
    return ""


def check_version(z: zipfile.ZipFile) -> None:
    """Warn when the baked schedule is not the one AT is currently running.

    Advisory only: needs an API key, and a build must never fail because a
    key is absent or AT's API is briefly down. A stale schedule degrades the
    planner quietly, so it is worth a loud line in the build log.
    """
    import os
    key = os.environ.get("AT_API_KEY") or ""
    local = feed_version(z)
    if not key:
        print(f"feed_version (baked): {local or 'unknown'} - live check skipped, no AT_API_KEY")
        return
    try:
        req = urllib.request.Request(VERSIONS_URL,
                                     headers={"Ocp-Apim-Subscription-Key": key})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read()).get("data") or []
        live = [(d.get("attributes") or {}).get("feed_version", "") for d in data]
    except Exception as e:
        print(f"feed_version check skipped ({type(e).__name__}) - baked: {local or 'unknown'}")
        return
    if local and live and local not in live:
        print("WARNING: baked GTFS is NOT the schedule AT is currently running")
        print(f"  baked: {local}")
        print(f"  live : {', '.join(live)}")
        print("  realtime trip_ids may not match; rebuild to refresh.")
    else:
        print(f"feed_version OK: {local or live}")


def main() -> None:
    download()
    z = zipfile.ZipFile(ZIP)
    check_version(z)

    def rows(name):
        with z.open(name) as f:
            yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))

    routes = {r["route_id"]: r for r in rows("routes.txt")}
    rail_route_ids = {rid for rid, r in routes.items() if r["route_type"] == "2"}
    ferry_route_ids = {rid for rid, r in routes.items() if r["route_type"] == "4"}

    trips = [t for t in rows("trips.txt") if t["route_id"] in rail_route_ids]
    ferry_trips = [t for t in rows("trips.txt") if t["route_id"] in ferry_route_ids]
    rail_trip_ids = {t["trip_id"] for t in trips}
    rail_shape_ids = {t["shape_id"] for t in trips if t.get("shape_id")}
    print(f"rail: {len(rail_route_ids)} routes, {len(trips)} trips, {len(rail_shape_ids)} shapes")

    # stop_times for rail trips -> stop sequence per shape, and the rail stop set
    trip_shape = {t["trip_id"]: t["shape_id"] for t in trips}
    shape_stops: dict[str, dict[int, str]] = defaultdict(dict)
    rail_stop_ids: set[str] = set()
    # scheduled runtime between consecutive stops, per trip
    trip_times: dict[str, list[tuple[int, str, int]]] = defaultdict(list)

    def hms(s: str) -> int | None:
        try:
            h, m, sec = s.split(":")
            return int(h) * 3600 + int(m) * 60 + int(sec)
        except Exception:
            return None

    for st in rows("stop_times.txt"):
        tid = st["trip_id"]
        if tid not in rail_trip_ids:
            continue
        rail_stop_ids.add(st["stop_id"])
        sh = trip_shape.get(tid)
        if sh:
            shape_stops[sh][int(st["stop_sequence"])] = st["stop_id"]
        t = hms(st.get("departure_time") or st.get("arrival_time") or "")
        if t is not None:
            trip_times[tid].append((int(st["stop_sequence"]), st["stop_id"], t))

    stops_all = {s["stop_id"]: s for s in rows("stops.txt")}
    stops: dict[str, dict] = {}
    id_to_code: dict[str, str] = {}
    for sid in rail_stop_ids:
        s = stops_all.get(sid)
        if not s or not s.get("stop_code"):
            continue
        code = s["stop_code"]
        id_to_code[sid] = code
        stops[code] = {"name": s["stop_name"].replace(" Train Station", ""),
                       "lat": float(s["stop_lat"]), "lon": float(s["stop_lon"])}
    print("rail stops with codes:", len(stops))

    # Ferry data is deliberately small and server-only: live vehicle positions
    # already carry coordinates, so the browser needs no ferry geometry. The
    # route and final scheduled stop are enough to label a vessel honestly.
    ferry_routes = {}
    for rid in ferry_route_ids:
        r = routes[rid]
        ferry_routes[rid] = {
            "name": r.get("route_short_name") or r.get("route_long_name") or rid,
            "colour": "#2a8cc8",
        }
    ferry_stop_names = {sid: s.get("stop_name") for sid, s in stops_all.items()}
    ferry_calls: dict[str, list[tuple[int, str]]] = defaultdict(list)
    ferry_trip_route = {t["trip_id"]: t["route_id"] for t in ferry_trips}
    for st in rows("stop_times.txt"):
        if st["trip_id"] in ferry_trip_route:
            ferry_calls[st["trip_id"]].append((int(st["stop_sequence"]), st["stop_id"]))
    ferry_trips_rt = {}
    for tid, rid in ferry_trip_route.items():
        calls = sorted(ferry_calls.get(tid, []))
        dest = ferry_stop_names.get(calls[-1][1]) if calls else None
        ferry_trips_rt[tid] = {"route_id": rid,
                               "route": ferry_routes[rid]["name"],
                               "dest": dest}
    print(f"ferries: {len(ferry_routes)} routes, {len(ferry_trips_rt)} trips")

    # Ferry terminals + piers + per-trip schedules + route shapes, for the
    # terminal departure boards and pages. A SEPARATE payload from the
    # ferry_routes/ferry_trips_rt pair above, which stay exactly as they were:
    # those are keyed by route_id/trip_id for the live vessel layer, and
    # live.py's FERRY_ROUTES/FERRY_TRIPS/FERRY_ROUTE_IDS (and test_ferries.py)
    # depend on that exact shape. This block feeds journey.py's ferry
    # departures board instead, same relationship rail's trips_rt has to
    # journey.departures_at().
    # A MISSING file is None, not []: build_ferry_geo must be able to tell
    # "no calendar evidence" from "a calendar that says no service"
    # (review t_e1046cd2 finding 1). Both missing -> no calendar keys baked
    # -> every board says "no calendar", never "nothing scheduled".
    # Read through zip_table_reader, not rows(): the calendar header must
    # survive to be validated (duplicate / missing columns, header-only
    # files -- review t_27f4e5d5).
    ferry_geo = bake_ferry_geo(z, rows, routes, ferry_trips, stops_all, rows("shapes.txt"))
    ferry_problems = ferry_sanity_check(ferry_geo["terminals"], ferry_geo["routes"])
    if ferry_problems:
        ferry_version = feed_version(z) or "unknown"
        for problem in ferry_problems:
            print(f"FERRY GTFS SANITY FAIL: {problem}", file=sys.stderr)
        print(f"  feed_version: {ferry_version}", file=sys.stderr)
        if not keep_last_good_ferry(ferry_problems, ferry_version):
            print("no valid last-good ferry geometry; shipping an empty "
                  "ferry terminal layer", file=sys.stderr)
            (OUT / "ferry_geo.json").write_text(json.dumps(EMPTY_FERRY_GEO))
            (ROOT / "web" / "ferry_geo.json").write_text(
                json.dumps({"terminals": {}, "routes": {}, "shapes": {}}))
    else:
        fp = OUT / "ferry_geo.json"
        fp.write_text(json.dumps(ferry_geo))
        print("wrote", fp, fp.stat().st_size, "bytes")

        ferry_web_shapes = {}
        for key, sh in ferry_geo["rep_shape"].items():
            ferry_web_shapes[key] = {"route": key.split("|")[0],
                                     "path": simplify(ferry_geo["shapes"][sh])}
        ferry_web = {"terminals": ferry_geo["terminals"],
                    "routes": ferry_geo["routes"], "shapes": ferry_web_shapes}
        fwp = ROOT / "web" / "ferry_geo.json"
        fwp.write_text(json.dumps(ferry_web))
        print("wrote", fwp, fwp.stat().st_size, "bytes")
        (OUT / "ferry_geo_fallback.json").unlink(missing_ok=True)

    # Line and ferry timetables (server copy only). Built here, before the
    # rail sanity gate, because that gate RETURNS early on a collapsed feed
    # after restoring last-good geometry -- timetables have their own sanity
    # check and their own last-good restore, so they never ship empty from a
    # bad feed either way.
    write_timetables(z, rows, routes)
    # Station -> PARENT stop_code, for AT's departures board.
    #
    # serviceinfo/v1/departures/{stop_code} is keyed on stop_code (NOT the GTFS
    # stop_id - passing an id returns an empty board with HTTP 200, which looks
    # exactly like "nothing is running"). Querying the PARENT station code
    # returns every platform's movements in one call, each row tagged with its
    # own platform stop_code. That turns a 4-call fan-out per station into one.
    #
    # Measured: all 48 rail stations resolve to exactly one parent code, no
    # ambiguity. Baked here so the server needs no extra API call at runtime.
    parent_code: dict[str, str] = {}
    by_id = {s["stop_id"]: s for s in stops_all.values()}
    for sid in rail_stop_ids:
        s = stops_all.get(sid)
        if not s:
            continue
        pid = (s.get("parent_station") or "").strip()
        par = by_id.get(pid)
        if not par or not par.get("stop_code"):
            continue
        base = par["stop_name"].replace(" Train Station", "")
        base = re.sub(r"\s+\d+$", "", base)
        parent_code[base] = par["stop_code"]
    print("stations with a parent stop_code:", len(parent_code))

    # shapes
    pts: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    for sh in rows("shapes.txt"):
        sid = sh["shape_id"]
        if sid in rail_shape_ids:
            pts[sid].append((int(sh["shape_pt_sequence"]),
                             float(sh["shape_pt_lat"]), float(sh["shape_pt_lon"])))
    shapes = {sid: [[la, lo] for _, la, lo in sorted(v)] for sid, v in pts.items()}
    print("shape polylines:", len(shapes))

    # cumulative distance + project each stop of that shape onto it
    stop_on_shape: dict[str, dict[str, float]] = {}
    shape_cum: dict[str, list[float]] = {}
    for sid, poly in shapes.items():
        cum = [0.0]
        for i in range(1, len(poly)):
            cum.append(cum[-1] + haversine(poly[i - 1], poly[i]))
        shape_cum[sid] = cum
        m: dict[str, float] = {}
        for seq in sorted(shape_stops.get(sid, {})):
            code = id_to_code.get(shape_stops[sid][seq])
            if not code or code in m:
                continue
            tgt = (stops[code]["lat"], stops[code]["lon"])
            best_i = min(range(len(poly)), key=lambda i: haversine(poly[i], tgt))
            m[code] = cum[best_i]
        stop_on_shape[sid] = m

    # representative shape per (route_short_name, direction)
    rep: dict[str, str] = {}
    for t in trips:
        short = routes[t["route_id"]]["route_short_name"] or t["route_id"].split("-")[0]
        key = f"{short}|{t.get('direction_id','0')}"
        sh = t.get("shape_id")
        if not sh or sh not in shapes:
            continue
        if key not in rep or len(shapes[sh]) > len(shapes[rep[key]]):
            rep[key] = sh

    route_meta = {}
    for rid in rail_route_ids:
        short = routes[rid]["route_short_name"] or rid.split("-")[0]
        raw = (routes[rid].get("route_color") or "").strip()
        colour = COLOUR_OVERRIDE.get(short) or (f"#{raw}" if raw and raw != "000000"
                                                else LINE_COLOUR.get(short, "#2f80ed"))
        route_meta[short] = {
            "name": LINE_NAME.get(short, routes[rid].get("route_long_name") or short),
            "colour": colour,
        }

    problems = sanity_check(route_meta, stops)
    if problems:
        version = feed_version(z) or "unknown"
        if os.environ.get("GTFS_SANITY") == "off":
            print("WARNING: GTFS SANITY CHECK DISABLED; continuing with invalid feed",
                  file=sys.stderr)
            for problem in problems:
                print(f"GTFS SANITY WARNING: {problem}", file=sys.stderr)
            print(f"  feed_version: {version}", file=sys.stderr)
        else:
            for problem in problems:
                print(f"GTFS SANITY FAIL: {problem}", file=sys.stderr)
            print(f"  feed_version: {version}", file=sys.stderr)
            if keep_last_good(problems, version):
                return
            print("no valid last-good geometry; refusing to build", file=sys.stderr)
            raise SystemExit(1)

    # median scheduled hop duration between stop code pairs (route-scoped)
    hop_samples: dict[str, list[int]] = defaultdict(list)
    trip_route = {t["trip_id"]: (routes[t["route_id"]]["route_short_name"]
                                 or t["route_id"].split("-")[0]) for t in trips}
    for tid, seq in trip_times.items():
        seq.sort()
        r = trip_route.get(tid, "")
        for i in range(1, len(seq)):
            a, b = seq[i - 1], seq[i]
            ca, cb = id_to_code.get(a[1]), id_to_code.get(b[1])
            dt = b[2] - a[2]
            if ca and cb and 0 < dt < 3600:
                hop_samples[f"{r}|{ca}|{cb}"].append(dt)

    def median(v: list[int]) -> int:
        v = sorted(v)
        n = len(v)
        return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) // 2

    hops = {k: median(v) for k, v in hop_samples.items()}
    print("hop durations:", len(hops))

    # candidate shapes per route short name (for live journey matching)
    shapes_by_route: dict[str, list[str]] = defaultdict(list)
    for t in trips:
        short = routes[t["route_id"]]["route_short_name"] or t["route_id"].split("-")[0]
        sh = t.get("shape_id")
        if sh in shapes and sh not in shapes_by_route[short]:
            shapes_by_route[short].append(sh)

    # Per-trip schedule, keyed by GTFS trip_id. The realtime vehicle feed reports
    # trip_id, so this is what turns a GPS point into "next stop + ETA" without
    # polling anything: ordered [stop_code, seconds-after-midnight] pairs.
    #
    # Destination comes from the trip's LAST CALL, not trip_headsign. AT's rail
    # headsigns are operational strings carrying platform numbers, origins and
    # routing notes ("Pukekohe 3 Clockwise to Newmarket 2 Via NKT1, PPK2"), which
    # no passenger wants to read. The final stop is unambiguous.
    trips_rt: dict[str, dict] = {}
    for t in trips:
        tid = t["trip_id"]
        seq = sorted(trip_times.get(tid, []))
        calls = [[id_to_code[sid], secs] for _, sid, secs in seq if sid in id_to_code]
        if not calls:
            continue
        short = routes[t["route_id"]]["route_short_name"] or t["route_id"].split("-")[0]
        last = stops[calls[-1][0]]["name"]
        parts = last.rsplit(" ", 1)
        trips_rt[tid] = {
            "route": short,
            "head": parts[0] if len(parts) == 2 and parts[1].isdigit() else last,
            "dir": t.get("direction_id", "0"),
            "shape": t.get("shape_id") or "",
            "calls": calls,
            "service": t.get("service_id") or "",
        }
    print("trips with schedules:", len(trips_rt))

    data = {"parent_code": parent_code,
            "stops": stops, "shapes": shapes, "shape_cum": shape_cum,
            "stop_on_shape": stop_on_shape, "rep_shape": rep, "routes": route_meta,
            "shapes_by_route": dict(shapes_by_route), "hops": hops, "trips": trips_rt,
            # Ferry route/trip metadata supports the separate live vessel layer;
            # it has no effect on rail geometry or train-only consumers.
            "ferry_routes": ferry_routes, "ferry_trips": ferry_trips_rt,
            # GTFS stop_id -> stop_code. The realtime trip-updates feed reports
            # stop_id, while everything else here is keyed by code.
            "stop_ids": id_to_code}
    data.update(rail_calendar(z, rows, {tr["service"] for tr in trips_rt.values()}))
    p = OUT / "rail_geo.json"
    p.write_text(json.dumps(data))
    print("wrote", p, p.stat().st_size, "bytes")

    # slim copy for the browser: representative polylines only, simplified
    web_shapes = {}
    for key, sh in rep.items():
        web_shapes[key] = {"route": key.split("|")[0], "path": simplify(shapes[sh])}

    # ---------------------------------------------------------- station tiers
    # Which stations count as "major" is DERIVED FROM THE TIMETABLE, never a
    # hand-written list. A hardcoded set would be one person's opinion of
    # Auckland and would rot the moment AT opens a station or reroutes a line
    # (exactly what the CRL did: Britomart -> Waitemata, Mt Eden ->
    # Maungawhau). Recomputing it here means the map's label hierarchy tracks
    # the published schedule automatically.
    #
    # Computed at BUILD time, not in the browser: the inputs live in trips_rt,
    # which is part of the 12 MB server-side file and deliberately NOT shipped
    # to the client. Baking one integer per station keeps the browser file
    # small and spares every visitor from crunching ~1800 trips on load.
    #
    #   routes = distinct lines calling here   (interchange value)
    #   calls  = scheduled calls in the feed   (service volume)
    #   term   = trips starting/ending here    (terminus value)
    #
    # tier 1: 3+ routes, OR a heavy terminus (>=300), OR very high volume
    #         (>=1300 calls — what the CRL core stations show)
    # tier 2: more than one route, or a terminus of any size
    # tier 3: single-route intermediate stops
    routes_at: dict[str, set] = defaultdict(set)
    calls_at: Counter = Counter()
    term_at: Counter = Counter()

    def _base(code: str) -> str:
        s = stops.get(code)
        return re.sub(r"\s+\d+$", "", s["name"]) if s else ""

    for tr in trips_rt.values():
        names = [n for n in (_base(c[0]) for c in tr["calls"]) if n]
        for n in names:
            routes_at[n].add(tr["route"])
            calls_at[n] += 1
        if names:
            term_at[names[0]] += 1
            term_at[names[-1]] += 1

    def _tier(name: str) -> int:
        r, c, tm = len(routes_at[name]), calls_at[name], term_at[name]
        if r >= 3 or tm >= 300 or c >= 1300:
            return 1
        if r >= 2 or tm > 0:
            return 2
        return 3

    web_stops = {}
    for code, s in stops.items():
        web_stops[code] = dict(s, tier=_tier(_base(code)))
    tier_counts = Counter(v["tier"] for v in web_stops.values())
    print("station tiers (per platform):", dict(sorted(tier_counts.items())))
    majors = sorted({_base(c) for c, v in web_stops.items() if v["tier"] == 1})
    print("tier-1 stations (%d):" % len(majors), ", ".join(majors))

    web = {"stops": web_stops, "lines": web_shapes, "routes": route_meta}
    wp = Path(__file__).resolve().parent.parent / "web" / "rail_geo.json"
    wp.parent.mkdir(exist_ok=True)
    wp.write_text(json.dumps(web))
    print("wrote", wp, wp.stat().st_size, "bytes",
          {k: len(v["path"]) for k, v in web_shapes.items()})
    print("routes:", route_meta)
    (OUT / "geo_fallback.json").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
