#!/usr/bin/env python3
"""Discovery-content contracts (t_1867fddf): ferry terminal pages, station
delays/alerts/cancellations, rider-report copy, City Rail Link and line-name
copy, and the ferry board's service-day filter. Positive AND negative cases.

Deterministic where it matters: the ferry day filter runs on a synthetic
timetable + geometry; page tests use the real baked output (CI builds it with
build_static.py first) but assert relationships, not specific times.
"""
import asyncio
import io
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

_tmp = tempfile.mkdtemp(prefix="test_discovery_")
os.environ["FEEDBACK_DB"] = os.path.join(_tmp, "feedback.db")
os.environ["ARCHIVE_DB"] = "off"
os.environ["ORDER_LATCH"] = os.path.join(_tmp, "order_latch.json")
os.environ["TRAINS_CACHE"] = os.path.join(_tmp, "last_trains.json")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi.testclient import TestClient  # noqa: E402
import feedback  # noqa: E402
feedback.init_db()
import server  # noqa: E402
import pages  # noqa: E402
import journey  # noqa: E402
import timetables as tt  # noqa: E402

NZ = timezone(timedelta(hours=13))
AKL = journey.AKL


def ld_blocks(html_text):
    return [json.loads(m) for m in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html_text, re.S)]


def visible(html_text):
    t = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html_text)
    return " ".join(re.sub(r"(?s)<[^>]+>", " ", t).split())


def strip_asof(html_text):
    """The board minus its one "Departures as of HH:MM" line, so a check that
    an unavailable board shows NO departure times is not tripped by the clock
    line itself. Fails if the line is missing or repeated."""
    out, n = re.subn(r'<p class="sub asof">.*?</p>', "", html_text, flags=re.S)
    assert n == 1, f"expected one as-of line, found {n}"
    return out


class TestTerminalNames(unittest.TestCase):
    def test_mapping(self):
        f = pages.terminal_names
        self.assertEqual(f("Ferry Terminal - Half Moon Bay"),
                         ("Half Moon Bay Ferry Terminal", "Half Moon Bay"))
        self.assertEqual(f("Half Moon Bay Ferry Terminal - SeaLink"),
                         ("Half Moon Bay Ferry Terminal (SeaLink)", "Half Moon Bay (SeaLink)"))
        self.assertEqual(f("Hamer Street Ferry Terminal"),
                         ("Hamer Street Ferry Terminal", "Hamer Street"))
        # Negative: a name without the pattern is left alone, never mangled.
        self.assertEqual(f("Tiritiri Matangi Island Wharf"),
                         ("Tiritiri Matangi Island Wharf", "Tiritiri Matangi Island Wharf"))
        self.assertEqual(f(""), ("", ""))


class TestTerminalPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(server.app)
        cls.terms = pages.ferry_terminals()
        assert tt.data(), "output/timetables.json missing: run build_static"

    def page(self, t):
        r = self.c.get(f"/terminal/{pages.terminal_slug(t['name'])}")
        self.assertEqual(r.status_code, 200, t["name"])
        return r.text

    def test_every_terminal_has_display_name_schema_and_index_link(self):
        h1s = set()
        for t in self.terms:
            text = self.page(t)
            disp, _place = pages.terminal_names(t["name"])
            h1 = re.findall(r"<h1>(.*?)</h1>", text)
            self.assertEqual(h1, [pages._esc(disp)], t["name"])
            h1s.add(h1[0])
            lds = ld_blocks(text)
            place = next(d for d in lds if d.get("@type") == "BoatTerminal")
            self.assertEqual(place["name"], disp)
            self.assertIn("latitude", place["geo"])
            if disp != t["name"]:
                self.assertEqual(place["alternateName"], t["name"])
                self.assertIn("AT stop name: " + pages._esc(t["name"]), text)
            else:
                self.assertNotIn("alternateName", place)
            crumbs = next(d for d in lds if d.get("@type") == "BreadcrumbList")
            self.assertEqual(crumbs["itemListElement"][-1]["item"],
                             f"https://hoki.co.nz/terminal/{pages.terminal_slug(t['name'])}")
            self.assertIn('href="/timetables#ferry-terminals"', text)
            # Ferries have no rider reports: no report CTA or report copy here.
            self.assertNotIn("Report this train", text)
            self.assertNotIn("carriage", visible(text).lower())
            self.assertIn("scheduled times from Auckland Transport", text)
        self.assertEqual(len(h1s), len(self.terms))      # no duplicate headings

    def test_arrival_only_terminal_says_so_and_shows_no_summary(self):
        only_arr = [t for t in self.terms
                    if not pages._terminal_sailings(t["code"])[0]
                    and pages._terminal_sailings(t["code"])[1]]
        for t in only_arr:
            text = self.page(t)
            self.assertIn("but no departures from here", text)
            self.assertNotIn("Scheduled sailings from here", text)

    def test_stale_timetable_hides_summary_times(self):
        t = next(t for t in self.terms if pages._terminal_sailings(t["code"])[0])
        # The page takes "today" from the board's captured Auckland clock
        # (journey.akl_now), so the board and the expiry note share one date.
        orig = journey.akl_now
        end = tt.parse(tt.data()["feed_end"])
        win = tt.parse((tt.data().get("window") or [None, None])[-1] or "")
        last = max(x for x in (end, win) if x)
        journey.akl_now = lambda: datetime.combine(last + timedelta(days=1),
                                                   datetime.min.time(), AKL) + timedelta(hours=9)
        try:
            text = self.page(t)
        finally:
            journey.akl_now = orig
        self.assertIn("may be out of date", text)
        self.assertNotIn('<table class="sum">', text)

    def test_nearby_cross_links_both_ways(self):
        down = next(t for t in self.terms if t["name"] == "Ferry Terminal - Downtown")
        self.assertIn('href="/station/waitemata"', self.page(down))
        wt = self.c.get("/station/waitemata").text
        self.assertIn("Ferry terminals nearby", wt)
        self.assertIn(f'href="/terminal/{pages.terminal_slug(down["name"])}"', wt)
        # Negative: far from rail, and a station far from the harbour.
        hmb = next(t for t in self.terms if t["name"] == "Ferry Terminal - Half Moon Bay")
        self.assertNotIn("Train stations nearby", self.page(hmb))
        self.assertNotIn("Ferry terminals nearby", self.c.get("/station/papakura").text)
        for _p, m in pages._nearby(down["lat"], down["lon"], pages.stations()):
            self.assertLessEqual(m, pages.NEARBY_M)

    def test_timetables_index_links_every_terminal_and_crl(self):
        text = self.c.get("/timetables").text
        self.assertIn('id="ferry-terminals"', text)
        for t in self.terms:
            self.assertIn(f'href="/terminal/{pages.terminal_slug(t["name"])}"', text)
        self.assertIn('id="city-rail-link"', text)
        for s in pages.CRL_STATIONS:
            self.assertIn(f'href="/station/{pages.station_slug(s)}"', text)


class TestFerryBoard(unittest.TestCase):
    """Synthetic GTFS rows through build_static.build_ferry_geo() and
    journey.ferry_board(): exact, independent of AT's feed. One test per
    finding in review t_35579c71 (see each docstring)."""

    @classmethod
    def setUpClass(cls):
        import build_static
        stops = {}

        def st(sid, code, name, parent=""):
            stops[sid] = {"stop_id": sid, "stop_code": code, "stop_name": name,
                          "stop_lat": "-36.8", "stop_lon": "174.8", "parent_station": parent}
        st("TA", "A", "Ferry Terminal - Aport")
        st("TB", "B", "Ferry Terminal - Bport")
        st("TC", "C", "Ferry Terminal - Cport")
        st("a1", "a1", "Aport Pier 1", "TA")
        st("a2", "a2", "Aport Pier 2", "TA")
        st("b1", "b1", "Bport Pier 1", "TB")
        st("c1", "c1", "Cport Pier 1", "TC")
        routes = {"R1": {"route_id": "R1", "route_short_name": "TST"},
                  "R2": {"route_id": "R2", "route_short_name": "LOOP"},
                  "R3": {"route_id": "R3", "route_short_name": "WAI"}}
        trips, times = [], []

        def trip(tid, rid, sid, *calls):
            trips.append({"trip_id": tid, "route_id": rid, "service_id": sid,
                          "direction_id": "0", "shape_id": ""})
            for n, c in enumerate(calls, 1):
                stop_id, t = c[0], c[1]
                times.append({"trip_id": tid, "stop_id": stop_id, "stop_sequence": str(n),
                              "departure_time": t, "arrival_time": t,
                              "pickup_type": c[2] if len(c) > 2 else "0"})
        trip("T_WK", "R1", "WK", ("a1", "10:00:00"), ("b1", "10:10:00"))
        trip("T_WK2", "R1", "WK", ("a1", "10:00:00"), ("b1", "10:10:00"))
        trip("T_WKV", "R1", "WKV", ("a1", "10:00:00"), ("b1", "10:10:00"))
        trip("T_FRI", "R1", "FRI", ("a1", "10:40:00"), ("b1", "10:50:00"))
        # Waiheke-style: only sets down at Aport (pickup_type 1).
        trip("T_DROP", "R3", "WK", ("c1", "10:20:00"), ("a2", "10:30:00", "1"), ("b1", "10:45:00"))
        # Hobsonville-style loop: boards at Aport twice.
        trip("T_LOOP", "R2", "WK", ("a1", "06:15:00"), ("c1", "06:20:00"), ("a2", "06:25:00"),
             ("b1", "06:40:00"))
        trip("T_NIGHT", "R3", "DAILY", ("b1", "24:10:00"), ("a1", "24:30:00"), ("c1", "24:50:00"))
        trip("T_LATE", "R3", "DAILY", ("a1", "23:45:00"), ("c1", "23:55:00"))
        trip("T_EARLY", "R3", "DAILY", ("a1", "00:20:00"), ("c1", "00:40:00"))
        trip("T_DST", "R3", "DAILY", ("a1", "08:00:00"), ("c1", "08:10:00"))

        def cal(sid, days, start, end):
            r = {"service_id": sid, "start_date": start, "end_date": end}
            for i, d in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday",
                                   "saturday", "sunday")):
                r[d] = "1" if i in days else "0"
            return r
        calendar = [cal("WK", [0, 1, 2, 3], "20261201", "20270131"),
                    cal("WKV", [0, 1, 2, 3], "20261201", "20261209"),
                    cal("FRI", [4], "20261201", "20270131"),
                    cal("DAILY", range(7), "20261201", "20270630")]
        calendar_dates = [{"service_id": "WK", "date": "20261224", "exception_type": "2"},
                          {"service_id": "FRI", "date": "20261222", "exception_type": "1"}]
        cls.geo = build_static.build_ferry_geo(
            routes, trips, times, stops, [], calendar=calendar, calendar_dates=calendar_dates,
            feed_info={"feed_start_date": "20261201", "feed_end_date": "20270630"})

    def setUp(self):
        self.old_fg = journey._FG
        journey._FG = {k: self.geo[k] for k in ("terminals", "stops", "trips",
                                                 "service_dates", "calendar_window",
                                                 "service_unknown")}

    def tearDown(self):
        journey._FG = self.old_fg

    def board(self, *a, tz=None):
        y, m, d, hh, mm = a
        return journey.ferry_board("A", datetime(y, m, d, hh, mm, tzinfo=tz or AKL), 12)

    def rows(self, b):
        return [(r["dep"], r["route"], sorted(r["trip_ids"])) for r in b["departures"]]

    def test_build_bakes_exact_service_dates_and_pickup(self):
        g = self.geo
        self.assertEqual(g["calendar_window"], ["2026-12-01", "2027-06-30"])
        self.assertIn("2026-12-22", g["service_dates"]["FRI"])        # added date
        self.assertNotIn("2026-12-24", g["service_dates"]["WK"])      # removed date
        self.assertNotIn("2026-12-10", g["service_dates"]["WKV"])     # after end_date
        self.assertEqual(g["trips"]["T_DROP"]["nopick"], [1])
        self.assertNotIn("nopick", g["trips"]["T_WK"])

    def test_drop_off_only_call_is_never_a_departure(self):
        """Finding 1: Devonport listed a Waiheke ferry that only sets down there."""
        rows = self.rows(self.board(2026, 12, 10, 9, 30))
        self.assertNotIn("WAI", [r[1] for r in rows])
        # Its boardable call elsewhere is still a departure.
        cb = journey.ferry_board("C", datetime(2026, 12, 10, 10, 0, tzinfo=AKL), 12)
        self.assertIn(("10:20", "WAI", ["T_DROP"]), self.rows(cb))

    def test_loop_boards_twice(self):
        """Finding 1: Hobsonville's 06:25 second call of the 06:15 loop was dropped."""
        rows = [r for r in self.rows(self.board(2026, 12, 10, 6, 0)) if r[1] == "LOOP"]
        self.assertEqual(rows, [("06:15", "LOOP", ["T_LOOP"]), ("06:25", "LOOP", ["T_LOOP"])])

    def test_only_running_trip_ids_are_kept(self):
        """Finding 1: Pine Harbour 08:00 carried a non-running variant id."""
        self.assertEqual(self.rows(self.board(2026, 12, 10, 9, 30))[0],
                         ("10:00", "TST", ["T_WK", "T_WK2"]))
        # The day before, the variant really runs, so it is merged in.
        self.assertEqual(self.rows(self.board(2026, 12, 9, 9, 30))[0],
                         ("10:00", "TST", ["T_WK", "T_WK2", "T_WKV"]))

    def test_live_vessel_only_marks_a_verified_trip(self):
        row = self.board(2026, 12, 10, 9, 30)["departures"][0]
        old = server.STATE.get("data")
        try:
            now = int(datetime.now().timestamp())
            # A current, timestamped fix (fix_age_s) on each: only the
            # running-trip check differs between the two.
            server.STATE["data"] = {"ferries": [{"trip_id": "T_WKV", "fix_age_s": 5}],
                                    "ts": now}  # not running today
            server._mark_ferry_live([row])
            self.assertFalse(row.get("live"))
            server.STATE["data"] = {"ferries": [{"trip_id": "T_WK2", "fix_age_s": 5}], "ts": now}
            server._mark_ferry_live([row])
        finally:
            server.STATE["data"] = old
        self.assertTrue(row["live"])
        self.assertEqual(row["trip_id"], "T_WK2")

    def test_weekdays_and_calendar_exceptions_are_exact(self):
        """Finding 2: exception dates (incl. 'other') used to be unfiltered."""
        def tst(*a):
            return [r[0] for r in self.rows(self.board(*a)) if r[1] == "TST"]
        self.assertEqual(tst(2026, 12, 10, 9, 30), ["10:00"])            # Thu
        self.assertEqual(tst(2026, 12, 11, 9, 30), ["10:40"])            # Fri
        self.assertEqual(tst(2026, 12, 12, 9, 30), [])                   # Sat
        self.assertEqual(tst(2026, 12, 22, 9, 30), ["10:00", "10:40"])   # Tue + added FRI
        self.assertEqual(tst(2026, 12, 24, 9, 30), [])                   # Thu, WK removed

    def test_previous_service_day_after_midnight(self):
        """Finding 3: Thursday's 24:30 sailing vanished at midnight."""
        b = self.board(2026, 12, 11, 0, 10)
        self.assertEqual([(r["dep"], r["trip_id"], r["service_date"]) for r in b["departures"]],
                         [("00:20", "T_EARLY", "2026-12-11"), ("00:30", "T_NIGHT", "2026-12-10")])
        self.assertEqual(b["service_dates"], ["2026-12-10", "2026-12-11"])
        self.assertEqual(b["departures"][1]["mins_away"], 20)
        # Before midnight the window reaches into tomorrow's service day too.
        b = self.board(2026, 12, 10, 23, 30)
        self.assertEqual([(r["dep"], r["trip_id"], r["service_date"]) for r in b["departures"]],
                         [("23:45", "T_LATE", "2026-12-10"), ("00:20", "T_EARLY", "2026-12-11"),
                          ("00:30", "T_NIGHT", "2026-12-10")])

    def test_winter_time_uses_the_auckland_date(self):
        """Finding 3: 2027-06-04 11:30Z is Fri 23:30 NZST, not Sat 00:30."""
        b = journey.ferry_board("A", datetime(2027, 6, 4, 11, 30, tzinfo=timezone.utc), 12)
        self.assertTrue(b["now"].startswith("2027-06-04T23:30:00+12:00"), b["now"])
        self.assertEqual([(r["dep"], r["service_date"]) for r in b["departures"]],
                         [("23:45", "2027-06-04"), ("00:20", "2027-06-05"), ("00:30", "2027-06-04")])
        self.assertTrue(journey.AKL_EXACT)
        self.assertEqual(datetime(2027, 6, 4, 11, 30, tzinfo=timezone.utc).astimezone(journey.AKL)
                         .utcoffset(), timedelta(hours=12))

    def test_daylight_saving_change_day(self):
        # NZDT ends 03:00 -> 02:00 on Sun 4 Apr 2027. GTFS 08:00 is 08:00 NZST.
        b = self.board(2027, 4, 4, 7, 50)
        r = next(x for x in b["departures"] if x["trip_id"] == "T_DST")
        self.assertEqual((r["dep"], r["mins_away"]), ("08:00", 10))
        self.assertTrue(r["departs_at"].endswith("+12:00"))

    def test_outside_calendar_is_unavailable_with_no_rows(self):
        """Finding 2: expired/unsupported dates must not show unverified rows."""
        for a in ((2027, 7, 1, 9, 0), (2026, 11, 30, 9, 0), (2027, 6, 30, 23, 30)):
            b = self.board(*a)
            self.assertEqual((b["status"], b["reason"], b["departures"]),
                             ("unavailable", "outside-calendar", []), a)
            self.assertTrue(b["note"])
        self.assertEqual(self.board(2027, 6, 30, 9, 0)["status"], "ok")

    def test_build_without_calendar_is_unavailable(self):
        journey._FG = {k: self.geo[k] for k in ("terminals", "stops", "trips")}
        b = self.board(2026, 12, 10, 9, 30)
        self.assertEqual((b["status"], b["reason"], b["departures"]),
                         ("unavailable", "no-calendar", []))
        self.assertEqual(journey.ferry_departures_at("A", datetime(2026, 12, 10, 9, 30, tzinfo=AKL)), [])

    def test_unavailable_html_shows_reason_and_no_rows(self):
        b = self.board(2027, 7, 1, 9, 0)
        html_ = "\n".join(pages._ferry_departure_html([{"dep": "10:00", "dest": "X"}], b))
        self.assertIn('class="warn"', html_)
        self.assertIn("does not cover today", html_)
        self.assertNotIn("10:00", html_)
        ok = "\n".join(pages._ferry_departure_html([], self.board(2026, 12, 12, 21, 0)))
        self.assertIn("No sailings are scheduled to leave here in the next two hours", ok)


class TestFerryBoardConsumers(unittest.TestCase):
    """The HTML page, the JSON API and the map all get the same verdict from
    one captured clock (real baked build; dates relative to its calendar)."""

    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(server.app)
        fg = journey._ferry_geo()
        if not fg.get("calendar_window"):
            raise unittest.SkipTest("baked ferry_geo has no calendar: run build_static")
        cls.lo, cls.hi = (date.fromisoformat(x) for x in fg["calendar_window"])
        cls.term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")

    def at(self, when):
        orig = journey.akl_now
        journey.akl_now = lambda: when
        return orig

    def test_expired_calendar_is_unavailable_everywhere(self):
        when = datetime.combine(self.hi + timedelta(days=1), datetime.min.time(), AKL) + timedelta(hours=9)
        orig = self.at(when)
        try:
            api = self.c.get("/api/ferry/departures", params={"terminal": self.term["code"]}).json()
            page = self.c.get("/terminal/" + pages.terminal_slug(self.term["name"])).text
        finally:
            journey.akl_now = orig
        self.assertEqual((api["schedule_status"], api["schedule_reason"], api["departures"]),
                         ("unavailable", "outside-calendar", []))
        self.assertTrue(api["as_of"].startswith(when.date().isoformat()))
        sec = re.search(r"<h2>Next departures</h2>(.*?)<h2>", page, re.S).group(1)
        self.assertIn("does not cover today", sec)
        self.assertNotRegex(visible(strip_asof(sec)), r"\b\d\d:\d\d\b")
        self.assertIn("may be out of date", page)          # same date drives the summary
        self.assertNotIn('<table class="sum">', page)

    def test_in_calendar_is_ok_everywhere(self):
        d = self.lo + timedelta(days=1)
        when = datetime.combine(d, datetime.min.time(), AKL) + timedelta(hours=9)
        orig = self.at(when)
        try:
            api = self.c.get("/api/ferry/departures", params={"terminal": self.term["code"]}).json()
            page = self.c.get("/terminal/" + pages.terminal_slug(self.term["name"])).text
        finally:
            journey.akl_now = orig
        self.assertEqual(api["schedule_status"], "ok")
        self.assertIsNone(api["schedule_note"])
        self.assertTrue(all(r["service_date"] in api["service_dates"] for r in api["departures"]))
        self.assertNotIn("does not cover today", page)
        for r in api["departures"][:6]:
            self.assertIn(r["dep"], page)

    def test_agent_api_carries_the_verdict(self):
        import agent_api
        when = datetime.combine(self.hi + timedelta(days=1), datetime.min.time(), AKL) + timedelta(hours=9)
        orig = self.at(when)
        try:
            ctx = agent_api.Context(
                state=lambda: {}, departures=None, ferry_departures=server._agent_ferry_departures,
                stations=list, ferry_terminals=list, alerts=None, client_ip=None, bucket=None,
                admin_ok=None, revision="t")
            code, body = asyncio.run(agent_api.ferry_departures(ctx, self.term["code"], 8))
        finally:
            journey.akl_now = orig
        self.assertEqual(code, 200)
        self.assertEqual((body["data"]["schedule_status"], body["data"]["departures"]),
                         ("unavailable", []))
        self.assertIn("does not cover today", body["data"]["schedule_note"])

    def test_map_handles_unavailable_board(self):
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                               "index.html")).read()
        self.assertIn("d.schedule_status === 'unavailable'", js)
        self.assertIn("d.schedule_note", js)


def _raw_gtfs():
    """Raw GTFS rows from output/gtfs.zip (CI downloads it in build_static)."""
    import csv
    import io
    import zipfile
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "gtfs.zip")
    if not os.path.exists(p):
        return None
    z = zipfile.ZipFile(p)

    def rows(n):
        with z.open(n + ".txt") as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
    return rows


class TestFerryBoardAgainstRawGtfs(unittest.TestCase):
    """Recompute expected boards straight from raw GTFS text (no baked file,
    no journey helper) and compare row keys AND trip ids."""

    @classmethod
    def setUpClass(cls):
        rows = _raw_gtfs()
        if rows is None or not journey._ferry_geo().get("calendar_window"):
            raise unittest.SkipTest("output/gtfs.zip or ferry calendar missing")
        ymd = lambda s: date(int(s[:4]), int(s[4:6]), int(s[6:8]))  # noqa: E731
        info = next(rows("feed_info"))
        cls.f0, cls.f1 = ymd(info["feed_start_date"]), ymd(info["feed_end_date"])
        routes = {r["route_id"]: r["route_short_name"] for r in rows("routes") if r["route_type"] == "4"}
        trips = {r["trip_id"]: r for r in rows("trips") if r["route_id"] in routes}
        stops = {r["stop_id"]: r for r in rows("stops")}
        cal = {r["service_id"]: r for r in rows("calendar")}
        exc = {(r["service_id"], ymd(r["date"])): r["exception_type"] for r in rows("calendar_dates")}
        days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

        def active(sid, d):
            e = exc.get((sid, d))
            if e is not None:
                return e == "1"
            c = cal.get(sid)
            return bool(c and ymd(c["start_date"]) <= d <= ymd(c["end_date"])
                        and c[days[d.weekday()]] == "1")
        cls.active = staticmethod(active)
        bytrip = {}
        for r in rows("stop_times"):
            if r["trip_id"] in trips:
                bytrip.setdefault(r["trip_id"], []).append(r)
        cls.cand = {}
        for t, calls in bytrip.items():
            calls.sort(key=lambda x: int(x["stop_sequence"]))
            dest = stops[calls[-1]["stop_id"]]["stop_name"]
            for r in calls[:-1]:
                if r.get("pickup_type") == "1":
                    continue
                p = stops[r["stop_id"]]
                par = stops.get(p.get("parent_station") or "", p)
                h, m, s = map(int, r["departure_time"].split(":"))
                cls.cand.setdefault(par["stop_code"], []).append(
                    (h * 3600 + m * 60 + s, routes[trips[t]["route_id"]], p["stop_code"], t,
                     dest, trips[t]["service_id"]))

    def expected(self, term, now):
        want = {}
        for k in (-1, 0, 1):
            d = now.date() + timedelta(days=k)
            o = datetime(d.year, d.month, d.day, 12, tzinfo=AKL).astimezone(timezone.utc) - timedelta(hours=12)
            for s, rt, pier, t, dest, sid in self.cand.get(term, []):
                at = o + timedelta(seconds=s)
                if -60 <= (at - now).total_seconds() <= 7200 and self.active(sid, d):
                    want.setdefault((at.astimezone(AKL).isoformat(), rt, pier, dest), set()).add(t)
        return want

    def test_boards_match_raw_gtfs(self):
        checked = rows_seen = 0
        # Fixed relative to the feed (not the wall clock): every other day of
        # its first two weeks, at times either side of midnight and in the day.
        d0 = self.f0 + timedelta(days=1)
        dates = [d0 + timedelta(days=i) for i in range(0, 15, 2) if d0 + timedelta(days=i) < self.f1]
        for d in dates:
            for hh, mm in ((0, 10), (6, 0), (9, 0), (17, 0), (21, 0), (23, 50)):
                now = datetime(d.year, d.month, d.day, hh, mm, tzinfo=AKL)
                for term in journey._ferry_geo()["terminals"]:
                    b = journey.ferry_board(term, now, 12)
                    self.assertEqual(b["status"], "ok", (term, now))
                    want = self.expected(term, now)
                    got = {(r["departs_at"], r["route"], r["stop_code"], r["dest"]): set(r["trip_ids"])
                           for r in b["departures"]}
                    keys = sorted(want)
                    if len(keys) > 12:          # cap: compare strictly before the 12th instant
                        cut = keys[11][0]
                        want = {k: v for k, v in want.items() if k[0] < cut}
                        got = {k: v for k, v in got.items() if k[0] < cut}
                    self.assertEqual(got, want, (term, now.isoformat()))
                    checked += 1
                    rows_seen += len(got)
        self.assertGreater(checked, 300)
        self.assertGreater(rows_seen, 500)

    def test_terminal_summary_counts_only_boardable_running_calls(self):
        """Finding 1: the advertised per-day summary must match boardable calls."""
        checked = 0
        for t in pages.ferry_terminals():
            sailings, _arr = pages._terminal_sailings(t["code"])
            for s in sailings:
                rc = next(c for c, e in tt.ferry_routes() if e is s["route"])
                for g in s["groups"]:
                    d = date.fromisoformat(g["g"]["date"])
                    raw = sorted(sec // 60 for sec, rt, _p, _t, _d, sid in self.cand.get(t["code"], [])
                                 if rt == rc and self.active(sid, d))
                    self.assertEqual((g["n"], g["first"], g["last"]),
                                     (len(raw), raw[0], raw[-1]), (t["name"], rc, g["g"]["slug"]))
                    self.assertNotIn(t["code"], [c for c, _n in g["dests"]])
                    checked += 1
        self.assertGreater(checked, 20)


class TestStationDelaysAlertsReports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(server.app)
        cls.st = pages.station_by_slug("newmarket")

    def test_delay_text(self):
        f = pages._delay_text
        self.assertEqual(f({"live": True, "dep": "08:05", "scheduled": "08:02"}),
                         "about 3 min late (scheduled 08:02)")
        self.assertEqual(f({"live": True, "dep": "08:00", "scheduled": "08:02"}),
                         "about 2 min early (scheduled 08:02)")
        self.assertEqual(f({"live": True, "dep": "08:03", "scheduled": "08:02"}),
                         "within a minute of schedule")
        self.assertEqual(f({"live": True, "dep": "00:02", "scheduled": "23:58"}),
                         "about 4 min late (scheduled 23:58)")
        # Negative: not tracked, or no scheduled time -> no delay claim.
        self.assertIsNone(f({"live": False, "dep": "08:05", "scheduled": "08:02"}))
        self.assertIsNone(f({"live": True, "dep": "08:05"}))
        self.assertIsNone(f({"live": True, "dep": "8.05", "scheduled": "08:02"}))

    def test_board_rows_label_live_scheduled_and_cancelled(self):
        deps = [{"dep": "08:05", "scheduled": "08:02", "live": True, "dest": "Pukekohe", "route": "S-C"},
                {"dep": "08:10", "scheduled": "08:10", "live": False, "dest": "Britomart", "route": "S-C"}]
        live_html = "\n".join(pages._departure_html(deps, "at-live"))
        self.assertIn("expected, about 3 min late (scheduled 08:02)", live_html)
        self.assertIn("scheduled time, not tracked", live_html)
        tt_html = "\n".join(pages._departure_html(
            [{"dep": "08:10", "dest": "Swanson", "route": "E-W", "cancelled": True},
             {"dep": "08:20", "dest": "Swanson", "route": "E-W"}], "timetable"))
        self.assertIn("cancelled by AT", tt_html)
        self.assertIn("do not show delays", tt_html)
        self.assertIn("Cancellations and skipped stops AT has published are marked", tt_html)
        # Negative: a timetable board never claims lateness or tracking.
        self.assertNotIn(" late", tt_html)
        self.assertNotIn("not tracked", tt_html)
        self.assertNotIn("expected", tt_html)

    def test_tracked_row_without_scheduled_time_is_expected_not_scheduled(self):
        """Review t_35579c71 finding 4: board.to_departures() marks a monitored
        row with an expected but no scheduled time live=True; it must read as
        AT's expected time, never 'scheduled time, not tracked'."""
        import board
        exp = (datetime.now(timezone.utc) + timedelta(minutes=5))
        mv = {"expectedDepartureTime": exp.isoformat(), "monitored": True,
              "destinationDisplay": "Fixture", "route_short_name": "E-W"}
        rows = board.to_departures([mv], [], {}, 6)
        self.assertTrue(rows and rows[0].get("live"), rows)
        self.assertFalse(rows[0].get("scheduled"))
        html_ = "\n".join(pages._departure_html(rows, "at-live"))
        out = visible(html_[html_.index('<ul class="deps">'):])
        self.assertIn("expected time, tracked by AT", out)
        self.assertNotIn("scheduled time, not tracked", out)
        self.assertNotRegex(out, r"\b(late|early)\b")

    def test_timetable_fallback_shows_skips_and_unchecked_cancellations(self):
        rows = [{"dep": "08:20", "dest": "Swanson", "route": "E-W",
                 "skipped_stops": ["Mount Albert", "Avondale"]}]
        out = visible("\n".join(pages._departure_html(rows, "timetable", cancellations_checked=False)))
        self.assertIn("AT says it will not stop at Mount Albert, Avondale", out)
        self.assertIn("cancellation data could not be checked", out)
        self.assertNotIn("are marked", out)
        old = server.STATE.get("data")
        try:
            server.STATE["data"] = None
            self.assertFalse(server._cancellations_checked())
            server.STATE["data"] = {"cancellations": {}, "ts": int(datetime.now().timestamp())}
            self.assertTrue(server._cancellations_checked())
            server.STATE["data"] = {"cancellations": {}, "ts": int(datetime.now().timestamp()),
                                    "stale": True}
            self.assertFalse(server._cancellations_checked())
            server.STATE["data"] = {"cancellations": {}, "ts": 1}
            self.assertFalse(server._cancellations_checked())
        finally:
            server.STATE["data"] = old

    def test_alerts_matching_and_escaping(self):
        payload = {"now": [
            {"id": "1", "header": "Lift out <script>x</script>", "description": "d" * 400,
             "routes": [], "stations": ["Newmarket"], "severity": "WARNING"},
            {"id": "2", "header": "South line works", "description": "",
             "routes": ["S-C-201"], "stations": []},
            {"id": "3", "header": "Unrelated", "routes": ["S-CX-1", "WEST"], "stations": ["Pukekohe"]}],
            "upcoming": [{"id": "4", "header": "Weekend closure", "routes": ["S-C-201"],
                          "stations": []}], "error": None}
        out = "\n".join(pages._alerts_html(payload, "Newmarket", ["S-C"]))
        self.assertIn("In force:</strong> Lift out &lt;script&gt;", out)
        self.assertNotIn("<script>x", out)
        self.assertIn("South line works", out)
        self.assertIn("Coming up:</strong> Weekend closure", out)
        self.assertNotIn("Unrelated", out)
        self.assertIn("…", out)
        self.assertNotIn("d" * 300, out)
        self.assertIn("Auckland Transport&rsquo;s service alerts feed", out)
        none = "\n".join(pages._alerts_html({"now": [], "upcoming": [], "error": None},
                                            "Newmarket", ["S-C"]))
        self.assertIn("No Auckland Transport service alerts", none)
        for bad in (None, {"now": [], "upcoming": [], "error": "no api key"}):
            self.assertIn("could not be loaded", "\n".join(pages._alerts_html(bad, "Newmarket", ["S-C"])))

    def test_stale_or_missing_alerts_never_say_no_alerts(self):
        """Review t_35579c71 finding 4: an out-of-date or absent snapshot is
        not evidence that there are no alerts."""
        stale_empty = visible("\n".join(pages._alerts_html(
            {"now": [], "upcoming": [], "stale": True, "error": None}, "Newmarket", ["S-C"])))
        self.assertNotIn("No Auckland Transport service alerts", stale_empty)
        self.assertIn("could not be confirmed as current", stale_empty)
        stale_hit = visible("\n".join(pages._alerts_html(
            {"now": [{"header": "Lift out", "stations": ["Newmarket"]}], "upcoming": [],
             "stale": True}, "Newmarket", ["S-C"])))
        self.assertIn("Lift out", stale_hit)
        self.assertIn("an out-of-date copy", stale_hit)
        # The internal feed answering with no alerts snapshot is an error, so
        # the station page says "could not be loaded", not "no alerts".
        import alerts as alerts_mod

        async def no_snapshot(_path):
            return None, 999, True
        orig_en, orig_get = alerts_mod.feed_client.enabled, alerts_mod.feed_client.get
        alerts_mod.feed_client.enabled, alerts_mod.feed_client.get = (lambda: True), no_snapshot
        try:
            p = asyncio.run(alerts_mod.fetch("", set(), set()))
        finally:
            alerts_mod.feed_client.enabled, alerts_mod.feed_client.get = orig_en, orig_get
        self.assertEqual(p["error"], "alerts snapshot unavailable")
        out = visible("\n".join(pages._alerts_html(p, "Newmarket", ["S-C"])))
        self.assertIn("could not be loaded", out)
        self.assertNotIn("No Auckland Transport service alerts", out)

    def test_station_route_alerts_timeout_and_payload(self):
        orig, orig_to = server.api_alerts, server.STATION_ALERTS_TIMEOUT_S

        async def slow():
            await asyncio.sleep(5)
            return {"now": [{"header": "never shown", "stations": ["Newmarket"]}]}

        async def fixture():
            return {"now": [{"header": "Signal fault near Newmarket", "stations": ["Newmarket"],
                             "routes": []}], "upcoming": [], "error": None}
        try:
            server.api_alerts, server.STATION_ALERTS_TIMEOUT_S = slow, 0.2
            t0 = datetime.now()
            r = self.c.get("/station/newmarket")
            self.assertLess((datetime.now() - t0).total_seconds(), 4.5)
            self.assertEqual(r.status_code, 200)
            self.assertIn("could not be loaded", r.text)
            self.assertNotIn("never shown", r.text)
            server.api_alerts = fixture
            r = self.c.get("/station/newmarket")
            self.assertIn("Signal fault near Newmarket", r.text)
        finally:
            server.api_alerts, server.STATION_ALERTS_TIMEOUT_S = orig, orig_to

    def test_timetable_fallback_marks_cancellations(self):
        orig_mv = server.board.movements
        orig_data = server.STATE.get("data")
        server.board.movements = lambda _codes: ([], "test: board off")
        try:
            deps = journey.departures_at("Newmarket", datetime.now(NZ), 6)
            if not deps:
                self.skipTest("no scheduled departures at this hour")
            server.STATE["data"] = {"cancellations": {deps[0]["trip_id"]: {"cancelled": True}},
                                    "ts": int(datetime.now().timestamp())}
            r = self.c.get("/station/newmarket")
        finally:
            server.board.movements = orig_mv
            server.STATE["data"] = orig_data
        self.assertIn("scheduled departures from the timetable", r.text)
        self.assertIn("cancelled by AT", r.text)

    def test_report_copy_is_accurate_and_attributed(self):
        for path in ("/station/newmarket", "/line/eastern-western"):
            text = self.c.get(path).text
            self.assertIn(pages.REPORTS_H2, text)
            self.assertIn("Report this train", text)
            self.assertIn("not Auckland Transport information", text)
            self.assertIn("no reports does not mean a carriage is fine", text)
        # Every category named in the copy is a real feedback category.
        for label in ("Smell", "Cleanliness", "Overcrowding", "Noise", "Accessibility"):
            self.assertIn(label, feedback.CATEGORIES.values())


class TestCrlAndLineNames(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(server.app)

    def test_crl_section_only_on_crl_stations_and_no_dates(self):
        for s in pages.CRL_STATIONS:
            text = self.c.get(f"/station/{pages.station_slug(s)}").text
            m = re.search(r"<h2>City Rail Link</h2>(.*?)<h2>", text, re.S)
            self.assertTrue(m, s)
            sec = m.group(1)
            self.assertIn('href="https://at.govt.nz/crl"', sec)
            self.assertNotRegex(sec, r"20\d\d|opened on|opening date|opens on")
            self.assertTrue(pages._routes_at(s), s)   # trains really call there
        for slug in ("newmarket", "britomart-not-a-slug", "papakura"):
            r = self.c.get(f"/station/{slug}")
            if r.status_code == 200:
                self.assertNotIn("<h2>City Rail Link</h2>", r.text)

    def test_line_pages_state_at_current_names(self):
        for slug, meta in pages.LINES.items():
            text = self.c.get(f"/line/{slug}").text
            if meta.get("at_name"):
                self.assertIn(f"Auckland Transport now calls this the <strong>{meta['at_name']}",
                              text)
            else:
                self.assertNotIn("now calls this", text)
            # Codes stay out of visible copy.
            self.assertNotRegex(visible(text), r"(?<![A-Za-z])[EOS]-[WC](?![A-Za-z])")


def _gtfs_rows_from(files: dict):
    """rows(name) over in-memory GTFS {"x.txt": [dict rows]}; a name that is
    not there raises KeyError exactly like zipfile does for a missing file."""
    def rows(name):
        if name not in files:
            raise KeyError(name)
        yield from (dict(r) for r in files[name])
    return rows


def _zip_rows(path, drop=(), replace=None):
    """rows(name) over a real GTFS zip, with some files removed or replaced."""
    import csv
    import io
    import zipfile
    z = zipfile.ZipFile(path)
    replace = replace or {}

    def rows(name):
        if name in drop:
            raise KeyError(name)
        if name in replace:
            yield from (dict(r) for r in replace[name])
            return
        with z.open(name) as f:
            yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
    return rows


def _bake(rows):
    """The production ferry bake (build_static.main's ferry block) over rows."""
    import build_static
    routes = {r["route_id"]: r for r in rows("routes.txt")}
    fr = {rid for rid, r in routes.items() if r.get("route_type") == "4"}
    trips = [t for t in rows("trips.txt") if t["route_id"] in fr]
    stops_all = {s["stop_id"]: s for s in rows("stops.txt")}
    if hasattr(build_static, "read_ferry_calendar"):
        cal, cd, info = build_static.read_ferry_calendar(rows)
    else:
        # 44982a3's main(): a missing calendar file became [] (the reviewer's
        # reproduction path), kept so the old head can be replayed.
        def read(n):
            try:
                return list(rows(n))
            except KeyError:
                return []
        cal, cd = read("calendar.txt"), read("calendar_dates.txt")
        info = (read("feed_info.txt") or [{}])[0]
    return build_static.build_ferry_geo(routes, trips, rows("stop_times.txt"), stops_all, [],
                                        calendar=cal, calendar_dates=cd, feed_info=info)


_FG_KEYS = ("terminals", "stops", "trips", "service_dates", "calendar_window", "service_unknown",
            "calendar_problems")


def _fg(geo):
    return {k: geo[k] for k in _FG_KEYS if k in geo}


class _RawOracle:
    """An independent board straight from raw GTFS rows: plain GTFS calendar
    semantics, boardable non-final calls, and times counted from noon minus
    12 h in Pacific/Auckland (zoneinfo directly, not journey's helpers).
    `shift` (days) re-dates the calendar: the oracle reads the ORIGINAL rows
    and asks whether date-minus-shift was a service day."""

    def __init__(self, rows, shift=0):
        from zoneinfo import ZoneInfo
        self.tz = ZoneInfo("Pacific/Auckland")
        self.shift = timedelta(days=shift)
        ymd = lambda s: date(int(s[:4]), int(s[4:6]), int(s[6:8]))  # noqa: E731
        self.ymd = ymd
        routes = {r["route_id"]: r["route_short_name"] for r in rows("routes.txt")
                  if r["route_type"] == "4"}
        trips = {r["trip_id"]: r for r in rows("trips.txt") if r["route_id"] in routes}
        stops = {r["stop_id"]: r for r in rows("stops.txt")}
        self.cal = {r["service_id"]: r for r in rows("calendar.txt")}
        self.exc = {(r["service_id"], ymd(r["date"])): r["exception_type"]
                    for r in rows("calendar_dates.txt")}
        info = next(rows("feed_info.txt"))
        self.f0, self.f1 = ymd(info["feed_start_date"]), ymd(info["feed_end_date"])
        bytrip = {}
        for r in rows("stop_times.txt"):
            if r["trip_id"] in trips:
                bytrip.setdefault(r["trip_id"], []).append(r)
        self.cand = {}
        for t, calls in bytrip.items():
            calls.sort(key=lambda x: int(x["stop_sequence"]))
            dest = stops[calls[-1]["stop_id"]]["stop_name"]
            for r in calls[:-1]:
                if (r.get("pickup_type") or "").strip() == "1":
                    continue
                p = stops[r["stop_id"]]
                par = stops.get(p.get("parent_station") or "", p)
                h, m, s = map(int, (r["departure_time"] or r["arrival_time"]).split(":"))
                self.cand.setdefault(par["stop_code"], []).append(
                    (h * 3600 + m * 60 + s, routes[trips[t]["route_id"]], p["stop_code"], t,
                     dest, trips[t]["service_id"]))

    def active(self, sid, d):
        d = d - self.shift
        e = self.exc.get((sid, d))
        if e is not None:
            return e == "1"
        c = self.cal.get(sid)
        days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        return bool(c and self.ymd(c["start_date"]) <= d <= self.ymd(c["end_date"])
                    and c[days[d.weekday()]] == "1")

    def board(self, term, now):
        want = {}
        local = now.astimezone(self.tz).date()
        for k in range(-2, 3):
            d = local + timedelta(days=k)
            o = datetime(d.year, d.month, d.day, 12, tzinfo=self.tz).astimezone(timezone.utc) \
                - timedelta(hours=12)
            for s, rt, pier, t, dest, sid in self.cand.get(term, []):
                at = o + timedelta(seconds=s)
                if -60 <= (at - now).total_seconds() <= 7200 and self.active(sid, d):
                    want.setdefault((at.astimezone(self.tz).isoformat(), rt, pier, dest), set()).add(t)
        return want


def _board_keys(b):
    return {(r["departs_at"], r["route"], r["stop_code"], r["dest"]): set(r["trip_ids"])
            for r in b["departures"]}


def _capped(want, got, limit=12):
    keys = sorted(want)
    if len(keys) > limit:          # compare strictly before the limit-th instant
        cut = keys[limit - 1][0]
        want = {k: v for k, v in want.items() if k[0] < cut}
        got = {k: v for k, v in got.items() if k[0] < cut}
    return want, got


def _dst_days(start, n=2):
    """The first n Pacific/Auckland clock-change dates on or after `start`."""
    from zoneinfo import ZoneInfo
    tz, out, d = ZoneInfo("Pacific/Auckland"), [], start
    while len(out) < n:
        if datetime(d.year, d.month, d.day, 0, 30, tzinfo=tz).utcoffset() != \
                datetime(d.year, d.month, d.day, 12, tzinfo=tz).utcoffset():
            out.append(d)
        d += timedelta(days=1)
    return out


def _section(page, name="Next departures"):
    return re.search(f"<h2>{name}</h2>(.*?)(?:<h2>|</main>)", page, re.S).group(1)


def _syn_files(trips_spec, calendar=None, calendar_dates=None, feed_info=None):
    """Tiny ferry GTFS: terminals A, B (stop codes), piers a1, b1.
    trips_spec = [(trip_id, service_id, [(stop_id, "HH:MM:SS"), ...])]."""
    stops = [{"stop_id": "TA", "stop_code": "A", "stop_name": "Ferry Terminal - Aport",
              "stop_lat": "-36.8", "stop_lon": "174.8", "parent_station": ""},
             {"stop_id": "TB", "stop_code": "B", "stop_name": "Ferry Terminal - Bport",
              "stop_lat": "-36.8", "stop_lon": "174.9", "parent_station": ""},
             {"stop_id": "a1", "stop_code": "a1", "stop_name": "Aport Pier 1",
              "stop_lat": "-36.8", "stop_lon": "174.8", "parent_station": "TA"},
             {"stop_id": "b1", "stop_code": "b1", "stop_name": "Bport Pier 1",
              "stop_lat": "-36.8", "stop_lon": "174.9", "parent_station": "TB"}]
    trips, times = [], []
    for tid, sid, calls in trips_spec:
        trips.append({"trip_id": tid, "route_id": "R", "service_id": sid,
                      "direction_id": "0", "shape_id": ""})
        for n, (stop_id, t) in enumerate(calls, 1):
            times.append({"trip_id": tid, "stop_id": stop_id, "stop_sequence": str(n),
                          "arrival_time": t, "departure_time": t, "pickup_type": "0"})
    files = {"routes.txt": [{"route_id": "R", "route_short_name": "SYN", "route_type": "4"}],
             "trips.txt": trips, "stop_times.txt": times, "stops.txt": stops}
    if calendar is not None:
        files["calendar.txt"] = calendar
    if calendar_dates is not None:
        files["calendar_dates.txt"] = calendar_dates
    if feed_info is not None:
        files["feed_info.txt"] = [feed_info]
    return files


def _cal(sid, days, start, end, **over):
    r = {"service_id": sid, "start_date": start, "end_date": end}
    for i, d in enumerate(("monday", "tuesday", "wednesday", "thursday", "friday",
                           "saturday", "sunday")):
        r[d] = "1" if i in days else "0"
    r.update(over)
    return r


class TestReReviewE1046cd2(unittest.TestCase):
    """Review t_e1046cd2 of PR #51 at 44982a3: one group per finding. Every
    test here fails on 44982a3 and passes on the fix (see STATE.md)."""

    INFO = {"feed_start_date": "20270901", "feed_end_date": "20271031"}

    def setUp(self):
        self.old_fg = journey._FG
        self.c = TestClient(server.app)

    def tearDown(self):
        journey._FG = self.old_fg

    def at(self, when):
        return patch.object(journey, "akl_now", return_value=when)

    def agent_ctx(self):
        import agent_api
        return agent_api, agent_api.Context(
            state=lambda: server.STATE, departures=server._agent_departures,
            ferry_departures=server._agent_ferry_departures, stations=journey.stations,
            ferry_terminals=journey.ferry_terminals, alerts=None, client_ip=None, bucket=None,
            admin_ok=None, revision="t")

    # ---------------------------------------------------------- finding 1
    def test_f1_missing_calendar_files_never_mean_no_service(self):
        """Both calendar files missing at bake, feed_info still present: the
        board said "ok", no rows (= nothing scheduled). Must be unavailable."""
        files = _syn_files([("T1", "S", [("a1", "10:00:00"), ("b1", "10:30:00")])],
                           feed_info=self.INFO)
        geo = _bake(_gtfs_rows_from(files))
        journey._FG = _fg(geo)
        b = journey.ferry_board("A", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
        self.assertEqual((b["status"], b["departures"]), ("unavailable", []), b)
        self.assertEqual(b["reason"], "no-calendar")
        # The exact 44982a3 call (missing file passed as []) is unavailable too.
        import build_static
        rows = _gtfs_rows_from(files)
        routes = {r["route_id"]: r for r in rows("routes.txt")}
        geo2 = build_static.build_ferry_geo(routes, list(rows("trips.txt")), rows("stop_times.txt"),
                                            {s["stop_id"]: s for s in rows("stops.txt")}, [],
                                            calendar=[], calendar_dates=[], feed_info=self.INFO)
        journey._FG = _fg(geo2)
        b = journey.ferry_board("A", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
        self.assertEqual((b["status"], b["reason"]), ("unavailable", "no-calendar"))

    def test_f1_calendar_dates_only_feed_is_supported(self):
        files = _syn_files([("T1", "S", [("a1", "10:00:00"), ("b1", "10:30:00")])],
                           calendar_dates=[{"service_id": "S", "date": "20270908",
                                            "exception_type": "1"}],
                           feed_info=self.INFO)
        journey._FG = _fg(_bake(_gtfs_rows_from(files)))
        b = journey.ferry_board("A", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
        self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]), ("ok", ["T1"]))
        b = journey.ferry_board("A", datetime(2027, 9, 9, 9, 30, tzinfo=AKL))
        self.assertEqual((b["status"], b["departures"]), ("ok", []))     # genuinely no service

    def test_f1_malformed_or_missing_service_calendar_is_unverifiable(self):
        good = _cal("G", range(7), "20270901", "20271031")
        spec = [("TG", "G", [("a1", "09:00:00"), ("b1", "09:30:00")]),
                ("TX", "X", [("a1", "10:00:00"), ("b1", "10:30:00")]),
                ("TBX", "X", [("b1", "13:00:00"), ("a1", "13:30:00")])]
        cases = {
            "service in neither file": ([good], []),
            "weekday flag not 0/1": ([good, _cal("X", range(7), "20270901", "20271031",
                                                 wednesday="y")], []),
            "empty weekday flag": ([good, _cal("X", range(7), "20270901", "20271031",
                                               friday="")], []),
            "dashed date": ([good, _cal("X", range(7), "2027-09-01", "20271031")], []),
            "end before start": ([good, _cal("X", range(7), "20271031", "20270901")], []),
            "unknown exception_type": ([good, _cal("X", range(7), "20270901", "20271031")],
                                       [{"service_id": "X", "date": "20270915",
                                         "exception_type": "3"}]),
            "bad exception date": ([good, _cal("X", range(7), "20270901", "20271031")],
                                   [{"service_id": "X", "date": "2027091",
                                     "exception_type": "2"}]),
            "conflicting duplicates": ([good, _cal("X", range(7), "20270901", "20271031")],
                                       [{"service_id": "X", "date": "20270915", "exception_type": "1"},
                                        {"service_id": "X", "date": "20270915", "exception_type": "2"}]),
            "two calendar rows": ([good, _cal("X", range(7), "20270901", "20271031"),
                                   _cal("X", [0], "20270901", "20271031")], []),
            "removal without base row": ([good], [{"service_id": "X", "date": "20270915",
                                                   "exception_type": "2"}]),
        }
        for name, (cal, cd) in cases.items():
            with self.subTest(name):
                files = _syn_files(spec, calendar=cal, calendar_dates=cd, feed_info=self.INFO)
                geo = _bake(_gtfs_rows_from(files))
                self.assertIn("X", geo.get("service_unknown", []), name)
                journey._FG = _fg(geo)
                b = journey.ferry_board("A", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
                self.assertEqual((b["status"], b["reason"], b["departures"]),
                                 ("unavailable", "calendar-incomplete", []), name)
                # A window with no unverifiable sailing from here is still exact.
                b = journey.ferry_board("A", datetime(2027, 9, 8, 7, 30, tzinfo=AKL))
                self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]),
                                 ("ok", ["TG"]), name)
                b = journey.ferry_board("B", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
                self.assertEqual(b["status"], "ok", name)
                b = journey.ferry_board("B", datetime(2027, 9, 8, 12, 0, tzinfo=AKL))
                self.assertEqual(b["status"], "unavailable", name)

    def test_f1_real_feed_calendar_loss_is_unavailable_on_every_surface(self):
        """Raw AT GTFS with its calendar files removed at bake: the terminal
        page, JSON API, agent API and map contract all say unavailable, while
        the unmodified raw feed really has sailings in that window."""
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "gtfs.zip")
        if not os.path.exists(p):
            self.skipTest("output/gtfs.zip missing: run build_static")
        oracle = _RawOracle(_zip_rows(p))
        when = datetime.combine(oracle.f0 + timedelta(days=8), datetime.min.time(), AKL) \
            + timedelta(hours=9)
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        self.assertTrue(oracle.board(term["code"], when), "raw feed has sailings then")
        agent_api, ctx = self.agent_ctx()
        page = "/terminal/" + pages.terminal_slug(term["name"])
        for drop, reason in (({"calendar.txt", "calendar_dates.txt"}, "no-calendar"),
                             ({"calendar.txt"}, None)):
            with self.subTest(drop=sorted(drop)):
                journey._FG = _fg(_bake(_zip_rows(p, drop=drop)))
                with self.at(when):
                    api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
                    html_ = _section(self.c.get(page).text)
                    _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
                want, got = _capped(oracle.board(term["code"], when), _board_keys(api))
                if api["schedule_status"] == "ok":
                    # Only acceptable if every raw sailing is still there.
                    self.assertEqual(got, want)
                    continue
                if reason:
                    self.assertEqual(api["schedule_reason"], reason)
                self.assertEqual((api["schedule_status"], api["departures"]), ("unavailable", []))
                self.assertEqual((ag["data"]["schedule_status"], ag["data"]["departures"]),
                                 ("unavailable", []))
                self.assertEqual(ag["data"]["schedule_note"], api["schedule_note"])
                self.assertIn("no sailing times are shown", html_)
                self.assertNotIn("No sailings are scheduled", html_)
                self.assertNotRegex(visible(strip_asof(html_)), r"\b\d\d:\d\d\b")
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                               "index.html")).read()
        self.assertIn("d.schedule_status === 'unavailable'", js)

    # ---------------------------------------------------------- finding 2
    def test_f2_spring_forward_next_service_day_sailing_is_listed(self):
        """Sun 26 Sep 2027 GTFS 00:15 is Sat 25 Sep 23:15 NZST (noon-minus-12h
        on the change day). The Sat 21:30 board must list it, 105 min away."""
        journey._FG = {"terminals": {"A": {"piers": ["A"]}}, "stops": {},
                       "calendar_window": ["2027-09-24", "2027-09-28"],
                       "service_dates": {"Sunday": ["2027-09-26"]}, "service_unknown": [],
                       "trips": {"dst": {"service": "Sunday", "calls": [["A", 900], ["B", 1800]],
                                         "route": "F"}}}
        b = journey.ferry_board("A", datetime(2027, 9, 25, 21, 30, tzinfo=AKL))
        self.assertEqual(b["status"], "ok")
        self.assertEqual([(r["trip_id"], r["departs_at"], r["service_date"], r["mins_away"])
                          for r in b["departures"]],
                         [("dst", "2027-09-25T23:15:00+12:00", "2027-09-26", 105)])
        self.assertIn("2027-09-26", b["service_dates"])

    def test_f2_board_matches_independent_oracle_across_both_clock_changes(self):
        """Synthetic sailings at every awkward time either side of both clock
        changes, every 5 minutes for two days, against the raw oracle."""
        times = ["00:15:00", "00:45:00", "01:30:00", "02:15:00", "02:45:00", "03:30:00",
                 "05:00:00", "21:45:00", "22:30:00", "23:15:00", "23:59:00", "24:15:00",
                 "25:30:00", "26:45:00"]
        spec = []
        for i, t in enumerate(times):
            h, m, s = map(int, t.split(":"))
            arr = f"{h + 1:02d}:{m:02d}:{s:02d}"
            for sid in ("SAT", "SUN", "DAILY"):
                spec.append((f"{sid}-{i}", sid, [("a1", t), ("b1", arr)]))
        cal = [_cal("SAT", [5], "20270301", "20271231"), _cal("SUN", [6], "20270301", "20271231"),
               _cal("DAILY", range(7), "20270301", "20271231")]
        cd = [{"service_id": "DAILY", "date": "20270926", "exception_type": "2"},
              {"service_id": "SAT", "date": "20270404", "exception_type": "1"}]
        files = _syn_files(spec, calendar=cal, calendar_dates=cd,
                           feed_info={"feed_start_date": "20270301", "feed_end_date": "20271231"})
        rows = _gtfs_rows_from(files)
        journey._FG = _fg(_bake(rows))
        oracle = _RawOracle(rows)
        n = rows_seen = 0
        for change in (date(2027, 4, 4), date(2027, 9, 26)):
            t = datetime.combine(change - timedelta(days=1), datetime.min.time(), AKL)
            end = t + timedelta(days=2)
            while t < end:
                for term in ("A", "B"):
                    b = journey.ferry_board(term, t, 12)
                    self.assertEqual(b["status"], "ok", (term, t))
                    want, got = _capped(oracle.board(term, t), _board_keys(b))
                    self.assertEqual(got, want, (term, t.isoformat()))
                    n += 1
                    rows_seen += len(got)
                t = (t.astimezone(timezone.utc) + timedelta(minutes=5)).astimezone(AKL)
        self.assertGreater(n, 2000)
        self.assertGreater(rows_seen, 1000)

    def test_f2_real_feed_redated_across_clock_changes_matches_raw(self):
        """The real AT ferry timetable, re-dated by whole weeks so its calendar
        spans each Auckland clock change, baked by the production code and
        compared with the raw-GTFS oracle every 15 minutes, every terminal."""
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "gtfs.zip")
        if not os.path.exists(p):
            self.skipTest("output/gtfs.zip missing: run build_static")
        raw = _zip_rows(p)
        base = _RawOracle(raw)
        if (base.f1 - base.f0).days < 20:
            self.skipTest("feed too short to re-date")
        fmt = lambda d: d.strftime("%Y%m%d")  # noqa: E731
        n = rows_seen = 0
        for change in _dst_days(base.f0 + timedelta(days=1), 2):
            shift = 7 * ((change - base.f0).days // 7 - 1)      # change lands in week 2
            sh = timedelta(days=shift)
            rep = {
                "calendar.txt": [dict(r, start_date=fmt(base.ymd(r["start_date"]) + sh),
                                      end_date=fmt(base.ymd(r["end_date"]) + sh))
                                 for r in raw("calendar.txt")],
                "calendar_dates.txt": [dict(r, date=fmt(base.ymd(r["date"]) + sh))
                                       for r in raw("calendar_dates.txt")],
                "feed_info.txt": [dict(r, feed_start_date=fmt(base.f0 + sh),
                                       feed_end_date=fmt(base.f1 + sh))
                                  for r in raw("feed_info.txt")],
            }
            journey._FG = _fg(_bake(_zip_rows(p, replace=rep)))
            oracle = _RawOracle(raw, shift=shift)
            t = datetime.combine(change - timedelta(days=1), datetime.min.time(), AKL) \
                + timedelta(hours=18)
            end = t + timedelta(hours=36)
            while t < end:
                for term in journey._FG["terminals"]:
                    b = journey.ferry_board(term, t, 12)
                    self.assertEqual(b["status"], "ok", (term, t))
                    want, got = _capped(oracle.board(term, t), _board_keys(b))
                    self.assertEqual(got, want, (change, term, t.isoformat()))
                    n += 1
                    rows_seen += len(got)
                t = (t.astimezone(timezone.utc) + timedelta(minutes=15)).astimezone(AKL)
        self.assertGreater(n, 2000)
        self.assertGreater(rows_seen, 1000)

    # ---------------------------------------------------------- finding 3
    def _real_calendar(self):
        fg = journey._ferry_geo()
        if not fg.get("calendar_window"):
            self.skipTest("baked ferry_geo has no calendar: run build_static")
        lo = date.fromisoformat(fg["calendar_window"][0])
        return datetime.combine(lo + timedelta(days=8), datetime.min.time(), AKL) + timedelta(hours=9)

    def test_f3_stale_vessel_position_is_never_live_on_any_surface(self):
        when = self._real_calendar()
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        page = "/terminal/" + pages.terminal_slug(term["name"])
        agent_api, ctx = self.agent_ctx()
        with self.at(when), patch.dict(server.STATE, {"data": None}):
            row = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()["departures"][0]
        tid, sd = row["trip_ids"][0], row["service_date"].replace("-", "")
        now = int(datetime.now().timestamp())
        cases = [
            ("stale flag", {"stale": True, "ts": now, "ferries": [{"trip_id": tid}]}, False, "stale"),
            ("day-old snapshot", {"ts": now - 86400, "ferries": [{"trip_id": tid}]}, False, "stale"),
            ("old fix", {"ts": now, "ferries": [{"trip_id": tid, "fix_age_s": 900}]}, False, "current"),
            ("other service day", {"ts": now, "ferries": [{"trip_id": tid, "fix_age_s": 5,
                                                           "start_date": "20000101"}]},
             False, "current"),
            ("current", {"ts": now, "ferries": [{"trip_id": tid, "fix_age_s": 5, "start_date": sd}]},
             True, "current"),
        ]
        for name, data, live_, status in cases:
            with self.subTest(name), self.at(when), patch.dict(server.STATE, {"data": data}):
                api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
                html_ = _section(self.c.get(page).text)
                _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
                r0 = next(r for r in api["departures"] if tid in r["trip_ids"])
                a0 = next(r for r in ag["data"]["departures"] if r["time"] == r0["dep"])
                self.assertIs(bool(r0.get("live")), live_)
                self.assertIs(a0["vessel_tracked_live"], live_)
                self.assertEqual(bool(re.search(r"<li><strong>[^\n]*live vessel", html_)), live_)
                self.assertEqual(api.get("vessel_positions"), status)
                self.assertEqual(ag["data"].get("vessel_positions"), status)
                self.assertEqual("Live vessel positions are out of date" in html_, status == "stale")
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                               "index.html")).read()
        self.assertIn("d.vessel_positions === 'stale'", js)

    def test_f3_stale_cancellation_is_never_definitive_on_any_surface(self):
        when = self._real_calendar()
        tid = journey.departures_at("Newmarket", when, 6)[0]["trip_id"]
        agent_api, ctx = self.agent_ctx()

        async def stale_alerts():
            return {"now": [], "upcoming": [], "stale": True}
        now = int(datetime.now().timestamp())
        for name, data, shown in (
                ("stale day-old", {"ts": now - 86400, "stale": True,
                                   "cancellations": {tid: {"cancelled": True}}}, False),
                ("day-old", {"ts": now - 86400, "cancellations": {tid: {"cancelled": True}}}, False),
                ("current", {"ts": now, "cancellations": {tid: {"cancelled": True}}}, True)):
            with self.subTest(name), self.at(when), \
                    patch.object(server.board, "movements", return_value=([], "fixture")), \
                    patch.object(server, "api_alerts", stale_alerts), \
                    patch.dict(server.STATE, {"data": data}):
                html_ = self.c.get("/station/newmarket").text
                api = self.c.get("/api/departures", params={"station": "Newmarket"}).json()
                _code, ag = asyncio.run(agent_api.departures(ctx, "Newmarket", 8))
                self.assertEqual("cancelled by AT" in html_, shown)
                self.assertEqual("cancellation data could not be checked" in html_, not shown)
                self.assertIs(api["cancellations_checked"], shown)
                self.assertEqual(any(r.get("cancelled") for r in api["departures"]), shown)
                self.assertIs(ag["meta"]["cancellations_checked"], shown)
                self.assertEqual(any(r.get("cancelled") for r in ag["data"]["departures"]), shown)
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                               "index.html")).read()
        self.assertIn("d.cancellations_checked === false", js)

    def test_f3_cancellation_for_another_service_day_is_not_applied(self):
        now = int(datetime.now().timestamp())
        with patch.dict(server.STATE, {"data": {"ts": now, "cancellations": {
                "T": {"cancelled": True, "start_date": "20261209"}}}}):
            other = [{"trip_id": "T", "service_date": "2026-12-10"}]
            same = [{"trip_id": "T", "service_date": "2026-12-09"}]
            undated = [{"trip_id": "T"}]
            self.assertEqual([server._mark_cancelled(x) for x in (other, same, undated)], [0, 1, 1])
            self.assertNotIn("cancelled", other[0])

    # ---------------------------------------------------------- finding 4
    def test_f4_agent_expiry_uses_the_board_auckland_date(self):
        """00:10 and 09:00 the day after the timetable ends are still 'yesterday'
        on a UTC host. The agent's schedule_past_end must agree with the board
        (unavailable) instead of following the host's date."""
        d = tt.data()
        if not d or not journey._ferry_geo().get("calendar_window"):
            self.skipTest("no baked timetable")
        last = max(x for x in (tt.parse(d.get("feed_end") or ""),
                               tt.parse(((d.get("window") or [None, None])[-1]) or "")) if x)
        day_after = datetime.combine(last + timedelta(days=1), datetime.min.time(), AKL)
        for when in (day_after + timedelta(minutes=10), day_after + timedelta(hours=9)):
            with self.subTest(when=when.isoformat()):
                self._f4_at(when, last)

    def _f4_at(self, when, last):
        utc_day = when.astimezone(timezone.utc).date()
        self.assertEqual(utc_day, last)            # the host's date.today() on UTC

        class HostDate(date):
            @classmethod
            def today(cls):
                return cls(utc_day.year, utc_day.month, utc_day.day)
        agent_api, ctx = self.agent_ctx()
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        with self.at(when), patch.object(agent_api, "date", HostDate), \
                patch.object(server.board, "movements", return_value=([], "fixture")), \
                patch.dict(server.STATE, {"data": None}):
            _c, ferry = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
            _c, rail = asyncio.run(agent_api.departures(ctx, "Newmarket", 8))
            _c, st = agent_api.stations(ctx)
            api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
        self.assertEqual(api["schedule_status"], "unavailable")
        self.assertEqual(ferry["data"]["schedule_status"], "unavailable")
        for body in (ferry, rail, st):
            self.assertIs(body["meta"]["schedule_past_end"], True)
        # And the evening before, both agree it is still current.
        with self.at(last_evening(last)), patch.object(agent_api, "date", HostDate):
            _c, st = agent_api.stations(ctx)
        self.assertIs(st["meta"]["schedule_past_end"], False)


def last_evening(last):
    return datetime.combine(last, datetime.min.time(), AKL) + timedelta(hours=20)


def _renamed(rows, old, new):
    """Rows as csv.DictReader yields them after a header column is renamed."""
    out = []
    for r in rows:
        r = dict(r)
        r[new] = r.pop(old)
        out.append(r)
    return out


def _dates_only(cal, cd):
    """calendar.txt + calendar_dates.txt -> an equivalent calendar_dates-only
    feed: one exception_type 1 row per running date (valid GTFS)."""
    days = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    run = {}
    for c in cal:
        d = date(int(c["start_date"][:4]), int(c["start_date"][4:6]), int(c["start_date"][6:]))
        end = date(int(c["end_date"][:4]), int(c["end_date"][4:6]), int(c["end_date"][6:]))
        while d <= end:
            if c[days[d.weekday()]] == "1":
                run.setdefault(c["service_id"], set()).add(d.strftime("%Y%m%d"))
            d += timedelta(days=1)
    for r in cd:
        s = run.setdefault(r["service_id"], set())
        (s.add if r["exception_type"] == "1" else s.discard)(r["date"])
    return [{"service_id": sid, "date": ds, "exception_type": "1"}
            for sid in sorted(run) for ds in sorted(run[sid])]


class TestReviewT8cd0d630(unittest.TestCase):
    """Review t_8cd0d630 of PR #51 at d91d539. g1: a PRESENT calendar file
    whose rows cannot be attributed to a service (renamed header, blank
    service_id, short or over-long rows) silently dropped exceptions and the
    board still said "ok". g2: a vessel fix with no observation timestamp was
    marked live. Every g1/g2 test fails on d91d539 (see STATE.md)."""

    # The same fixtures/helpers as the previous review's class, borrowed
    # rather than inherited so its tests do not run twice.
    INFO = TestReReviewE1046cd2.INFO
    setUp = TestReReviewE1046cd2.setUp
    tearDown = TestReReviewE1046cd2.tearDown
    at = TestReReviewE1046cd2.at
    agent_ctx = TestReReviewE1046cd2.agent_ctx
    _real_calendar = TestReReviewE1046cd2._real_calendar

    SPEC = [("TG", "G", [("a1", "09:00:00"), ("b1", "09:30:00")]),
            ("TX", "X", [("a1", "10:00:00"), ("b1", "10:30:00")]),
            ("TBX", "X", [("b1", "13:00:00"), ("a1", "13:30:00")])]

    # ---------------------------------------------------------- g1
    def test_g1_unattributable_calendar_rows_fail_closed(self):
        import build_static
        good = _cal("G", range(7), "20270901", "20271031")
        cx = _cal("X", range(7), "20270901", "20271031")
        rem = {"service_id": "X", "date": "20270908", "exception_type": "2"}
        cases = {
            "calendar_dates service_id header renamed":
                ([good, cx], _renamed([rem], "service_id", "service_code")),
            "calendar service_id header renamed":
                (_renamed([good, cx], "service_id", "service_code"), [rem]),
            "blank service_id in calendar_dates": ([good, cx], [dict(rem, service_id=" ")]),
            "calendar_dates row longer than its header": ([good, cx], [{**rem, None: ["x"]}]),
            "short calendar_dates row": ([good, cx], [dict(rem, exception_type=None)]),
            "calendar without a weekday column":
                ([{k: v for k, v in r.items() if k != "friday"} for r in (good, cx)], []),
        }
        for name, (cal, cd) in cases.items():
            with self.subTest(name):
                self.assertTrue(build_static.ferry_calendar_problems(cal, cd), name)
                sd, window, unknown = build_static.ferry_service_dates({"G", "X"}, cal, cd)
                self.assertEqual((sd, window, unknown), ({}, None, ["G", "X"]), name)
                files = _syn_files(self.SPEC, calendar=cal, calendar_dates=cd, feed_info=self.INFO)
                geo = _bake(_gtfs_rows_from(files))
                self.assertTrue(geo.get("calendar_problems"), name)
                self.assertNotIn("service_dates", geo, name)
                journey._FG = _fg(geo)
                # Every board, including a window that has no sailing at all:
                # with an unreadable calendar, not even "nothing scheduled"
                # is claimed.
                for code, h, m in (("A", 7, 30), ("A", 9, 30), ("B", 12, 0), ("A", 3, 0)):
                    b = journey.ferry_board(code, datetime(2027, 9, 8, h, m, tzinfo=AKL))
                    self.assertEqual((b["status"], b["reason"], b["departures"]),
                                     ("unavailable", "calendar-invalid", []), (name, code, h))

    def test_g1_valid_calendars_and_genuine_no_service_still_ok(self):
        import build_static
        good = _cal("G", range(7), "20270901", "20271031")
        cx = _cal("X", [0, 1, 3, 4, 5, 6], "20270901", "20271031")      # not Wednesdays
        cases = {
            "calendar plus header-only calendar_dates": ([good, cx], []),
            "calendar_dates.txt legally absent": ([good, cx], None),
            "calendar_dates only": (None, _dates_only([good, cx], [])),
            "both files, with exceptions": ([good, cx], [
                {"service_id": "X", "date": "20270909", "exception_type": "2"}]),
        }
        for name, (cal, cd) in cases.items():
            with self.subTest(name):
                self.assertEqual(build_static.ferry_calendar_problems(cal, cd), [], name)
                files = _syn_files(self.SPEC, calendar=cal, calendar_dates=cd, feed_info=self.INFO)
                geo = _bake(_gtfs_rows_from(files))
                self.assertNotIn("calendar_problems", geo, name)
                journey._FG = _fg(geo)
                b = journey.ferry_board("A", datetime(2027, 9, 7, 9, 30, tzinfo=AKL))   # Tue
                self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]),
                                 ("ok", ["TX"]), name)
                # Wednesday: X genuinely does not run -> "ok", no row for it.
                b = journey.ferry_board("A", datetime(2027, 9, 8, 9, 30, tzinfo=AKL))
                self.assertEqual((b["status"], b["departures"]), ("ok", []), name)
                # 03:00: nothing at all leaves -> "ok", nothing scheduled.
                b = journey.ferry_board("A", datetime(2027, 9, 8, 3, 0, tzinfo=AKL))
                self.assertEqual((b["status"], b["departures"]), ("ok", []), name)

    def _real_zip(self):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", "gtfs.zip")
        if not os.path.exists(p):
            self.skipTest("output/gtfs.zip missing: run build_static")
        return p

    def test_g1_real_feed_renamed_exception_header_fails_closed_on_every_surface(self):
        """The review's reproduction: real AT GTFS with ONLY calendar_dates.txt's
        service_id header renamed. Was "ok" with four wrong Downtown rows."""
        p = self._real_zip()
        cd = list(_zip_rows(p)("calendar_dates.txt"))
        if not cd:
            self.skipTest("this feed has no calendar exceptions")
        oracle = _RawOracle(_zip_rows(p))
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        when = datetime(2026, 12, 2, 6, tzinfo=AKL)            # the review's case
        if not (oracle.f0 <= when.date() <= oracle.f1):
            when = datetime.combine(oracle.f0 + timedelta(days=8), datetime.min.time(), AKL) \
                + timedelta(hours=9)
        self.assertTrue(oracle.board(term["code"], when), "raw feed has sailings then")
        geo = _bake(_zip_rows(p, replace={
            "calendar_dates.txt": _renamed(cd, "service_id", "service_code")}))
        self.assertTrue(geo.get("calendar_problems"))
        journey._FG = _fg(geo)
        agent_api, ctx = self.agent_ctx()
        page = "/terminal/" + pages.terminal_slug(term["name"])
        with self.at(when):
            api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
            html_ = _section(self.c.get(page).text)
            _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
        self.assertEqual((api["schedule_status"], api["schedule_reason"], api["departures"]),
                         ("unavailable", "calendar-invalid", []))
        self.assertEqual((ag["data"]["schedule_status"], ag["data"]["departures"]),
                         ("unavailable", []))
        self.assertEqual(ag["data"]["schedule_note"], api["schedule_note"])
        self.assertIn("could not be read", api["schedule_note"])
        self.assertIn("no sailing times are shown", html_)
        self.assertNotIn("published timetable for today", html_)
        self.assertNotRegex(visible(strip_asof(html_)), r"\b\d\d:\d\d\b")

    def test_g1_real_feed_as_calendar_dates_only_gives_identical_boards(self):
        """A valid calendar_dates-only rendering of the real AT feed must bake
        to exactly the same boards: every terminal, every exception date."""
        p = self._real_zip()
        rows = _zip_rows(p)
        cal, cd = list(rows("calendar.txt")), list(rows("calendar_dates.txt"))
        ref = _fg(_bake(_zip_rows(p)))
        alt = _fg(_bake(_zip_rows(p, drop={"calendar.txt"},
                                  replace={"calendar_dates.txt": _dates_only(cal, cd)})))
        self.assertNotIn("calendar_problems", alt)
        days = sorted({r["date"] for r in cd})[:40] or ["20261210"]
        n = 0
        for ds in days:
            for h in (6, 9, 13, 18, 23):
                when = datetime(int(ds[:4]), int(ds[4:6]), int(ds[6:]), h, tzinfo=AKL)
                for code in sorted(ref["terminals"]):
                    journey._FG = ref
                    a = journey.ferry_board(code, when, 100)
                    journey._FG = alt
                    b = journey.ferry_board(code, when, 100)
                    self.assertEqual(a, b, (code, when.isoformat()))
                    n += 1
        self.assertGreater(n, 100)

    # ---------------------------------------------------------- g2
    def test_g2_untimestamped_vessel_fix_is_never_live_on_any_surface(self):
        import live
        when = self._real_calendar()
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        page = "/terminal/" + pages.terminal_slug(term["name"])
        agent_api, ctx = self.agent_ctx()
        with self.at(when), patch.dict(server.STATE, {"data": None}):
            row = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()["departures"][0]
        tid, sd = row["trip_ids"][0], row["service_date"].replace("-", "")
        now = int(datetime.now().timestamp())
        rid = (live.FERRY_TRIPS.get(tid) or {}).get("route_id")
        self.assertTrue(rid, "baked ferry trip has a route")

        def entity(ts=None):
            v = {"trip": {"route_id": rid, "trip_id": tid, "start_date": sd},
                 "position": {"latitude": -36.84, "longitude": 174.77}}
            if ts is not None:
                v["timestamp"] = ts
            return {"vehicle": v}
        untimed = live.ferry_positions([entity()], now=now)
        timed = live.ferry_positions([entity(now - 4)], now=now)
        self.assertIsNone(untimed[0]["fix_age_s"])      # the real normalizer's output
        base = {"trip_id": tid, "start_date": sd}
        cases = [
            ("normalized fix with no vehicle timestamp", untimed, False),
            ("fix_age_s key absent", [dict(base)], False),
            ("fix_age_s None", [dict(base, fix_age_s=None)], False),
            ("fix_age_s not a number", [dict(base, fix_age_s="5")], False),
            ("fix_age_s a bool", [dict(base, fix_age_s=True)], False),
            ("fix_age_s NaN", [dict(base, fix_age_s=float("nan"))], False),
            ("fix timestamp an hour in the future", [dict(base, fix_age_s=-3600)], False),
            ("normalized fix with a current timestamp", timed, True),
            ("fix 5 s old", [dict(base, fix_age_s=5)], True),
        ]
        for name, ferries, live_ in cases:
            data = {"ts": now, "ferries": ferries}
            with self.subTest(name), self.at(when), patch.dict(server.STATE, {"data": data}):
                api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
                html_ = _section(self.c.get(page).text)
                _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
                r0 = next(r for r in api["departures"] if tid in r["trip_ids"])
                a0 = next(r for r in ag["data"]["departures"] if r["time"] == r0["dep"])
                self.assertIs(bool(r0.get("live")), live_, name)
                self.assertIs(a0["vessel_tracked_live"], live_, name)
                self.assertEqual(bool(re.search(r"<li><strong>[^\n]*live vessel", html_)), live_, name)
                self.assertEqual(api.get("vessel_positions"), "current", name)
        # The map: the board's live dot is the API's `live` (above); the
        # vessel card must not call an untimed fix a live position.
        js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web",
                               "index.html")).read()
        self.assertIn("'fix time unknown'", js)
        self.assertNotIn("'live position'", js)


# ---------------------------------------------------------------- t_27f4e5d5
def _csv_bytes(lines, eol="\r\n", bom=False):
    """GTFS file bytes from a list of rows (lists of str), via csv.writer.
    The default "\\r\\n" is csv.writer's own -- what the review's variant
    script wrote."""
    import csv
    import io
    b = io.StringIO()
    csv.writer(b, lineterminator=eol).writerows(lines)
    return (b"\xef\xbb\xbf" if bom else b"") + b.getvalue().encode()


class _OverlayZip:
    """A GTFS zip (anything with zipfile's `open(name)`) with some members
    replaced by exact bytes or removed -- so the bake reads real FILE BYTES
    through its own CSV reader, without rewriting a 100 MB stop_times.txt."""

    def __init__(self, base=None, replace=None, drop=()):
        import zipfile
        self.base = zipfile.ZipFile(base) if isinstance(base, str) else base
        self.replace, self.drop = dict(replace or {}), set(drop)

    def open(self, name, mode="r"):
        import io
        if name in self.drop:
            raise KeyError(name)
        if name in self.replace:
            return io.BytesIO(self.replace[name])
        if self.base is None:
            raise KeyError(name)
        return self.base.open(name)


def _main_ferry_bake(z, shapes=False):
    """build_static.main()'s ferry bake over zip `z`, at whichever head is
    under test: bake_ferry_geo() where it exists; otherwise 8f1570d's main()
    body verbatim (csv.DictReader rows straight into read_ferry_calendar),
    so the old head can be replayed."""
    import csv
    import io
    import build_static

    def rows(name):
        with z.open(name) as f:
            yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
    routes = {r["route_id"]: r for r in rows("routes.txt")}
    fr = {rid for rid, r in routes.items() if r["route_type"] == "4"}
    trips = [t for t in rows("trips.txt") if t["route_id"] in fr]
    stops_all = {s["stop_id"]: s for s in rows("stops.txt")}
    shp = rows("shapes.txt") if shapes else []
    if hasattr(build_static, "bake_ferry_geo"):
        return build_static.bake_ferry_geo(z, rows, routes, trips, stops_all, shp)
    cal, cd, info = build_static.read_ferry_calendar(rows)
    return build_static.build_ferry_geo(routes, trips, rows("stop_times.txt"), stops_all, shp,
                                        calendar=cal, calendar_dates=cd, feed_info=info)


def _syn_zip(spec, calendar=None, calendar_dates=None, feed_info=None, **raw):
    """_syn_files as a zip of CSV bytes; `raw` = {"calendar_dates.txt": bytes}
    overrides one member with exact bytes (or None to drop it)."""
    files = _syn_files(spec, calendar=calendar, calendar_dates=calendar_dates,
                       feed_info=feed_info)
    out = {}
    for name, rows in files.items():
        header = list(rows[0]) if rows else []
        out[name] = _csv_bytes([header] + [[r[k] for k in header] for r in rows])
    drop = set()
    for k, v in raw.items():
        name = k.replace("__", ".")
        if v is None:
            drop.add(name)
        else:
            out[name] = v
    return _OverlayZip(None, out, drop)


class TestReviewT27f4e5d5(unittest.TestCase):
    """Review t_27f4e5d5 of PR #51 at 8f1570d: the calendar header was lost
    before validation (rows went through csv.DictReader), so a DUPLICATED
    exception_type column (last value wins: removals became additions) and
    a header-only calendar_dates.txt with a BROKEN header (read as a valid
    empty file) both produced wrong ferry boards marked "ok". Every test
    here goes through the production byte-level reader on real CSV bytes
    and fails on 8f1570d (see STATE.md); the valid controls pass on both."""

    INFO = TestReReviewE1046cd2.INFO
    setUp = TestReReviewE1046cd2.setUp
    tearDown = TestReReviewE1046cd2.tearDown
    at = TestReReviewE1046cd2.at
    agent_ctx = TestReReviewE1046cd2.agent_ctx
    _real_zip = TestReviewT8cd0d630._real_zip

    # G runs daily; X runs daily except a calendar_dates REMOVAL on Wed
    # 8 Sep 2027. Board A at 09:30 that Wednesday must be "ok" and EMPTY;
    # a lost removal shows TX (10:00) -- a confidently wrong "ok" board.
    SPEC = TestReviewT8cd0d630.SPEC
    CD_HEAD = ["service_id", "date", "exception_type"]
    REM = ["X", "20270908", "2"]
    CAL_HEAD = ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday",
                "saturday", "sunday", "start_date", "end_date"]
    CAL = [["G"] + ["1"] * 7 + ["20270901", "20271031"],
           ["X"] + ["1"] * 7 + ["20270901", "20271031"]]
    WED = datetime(2027, 9, 8, 9, 30, tzinfo=AKL)

    def _zip(self, cd=None, cal=None, drop=()):
        raw = {"calendar__txt": cal if cal is not None else _csv_bytes([self.CAL_HEAD] + self.CAL),
               "calendar_dates__txt": cd if cd is not None
               else _csv_bytes([self.CD_HEAD, self.REM])}
        for n in drop:
            raw[n.replace(".", "__")] = None
        return _syn_zip(self.SPEC, feed_info=self.INFO, **raw)

    def _boards(self, geo):
        journey._FG = _fg(geo)
        return {(code, h, m): journey.ferry_board(code, datetime(2027, 9, 8, h, m, tzinfo=AKL))
                for code, h, m in (("A", 7, 30), ("A", 9, 30), ("B", 12, 0), ("A", 3, 0))}

    # ---------------------------------------------------------- h1
    def test_h1_malformed_calendar_headers_and_rows_fail_closed(self):
        """A systematic matrix of header and row faults, each as real file
        bytes. Every one must make EVERY board unavailable/calendar-invalid
        with no rows -- including the windows a wrong calendar would not
        even change (03:00): an untrustworthy file proves nothing."""
        H, R = self.CD_HEAD, self.REM
        cal_head_dup = self.CAL_HEAD + ["monday"]
        cd_cases = {
            # Header faults, with records.
            "duplicate exception_type column (review case)":
                _csv_bytes([H + ["exception_type"], R + ["1"]]),
            "duplicate exception_type column, same values": _csv_bytes([H + ["exception_type"], R + ["2"]]),
            "duplicate service_id column": _csv_bytes([H + ["service_id"], R + ["G"]]),
            "duplicate date column": _csv_bytes([H + ["date"], R + ["20270909"]]),
            "duplicate unknown column": _csv_bytes([H + ["note", "note"], R + ["a", "b"]]),
            "required column renamed": _csv_bytes([["service_code", "date", "exception_type"], R]),
            "required column absent": _csv_bytes([["service_id", "date"], R[:2]]),
            "header name padded with a space": _csv_bytes([[" service_id", "date", "exception_type"], R]),
            "header name in the wrong case": _csv_bytes([["Service_ID", "date", "exception_type"], R]),
            "header columns out of order vs values": _csv_bytes([["date", "service_id", "exception_type"], R]),
            # Header-only (no records): a valid empty file ONLY if the header is valid.
            "header-only, required column renamed (review case)":
                _csv_bytes([["service_code", "date", "exception_type"]]),
            "header-only, required column absent": _csv_bytes([["service_id", "date"]]),
            "header-only, duplicate column": _csv_bytes([H + ["date"]]),
            "header-only, wrong case": _csv_bytes([["SERVICE_ID", "DATE", "EXCEPTION_TYPE"]]),
            "zero-byte file (no header at all)": b"",
            "blank lines only (no header at all)": b"\r\n\r\n",
            # Unreadable bytes.
            "not UTF-8": _csv_bytes([H]) + b"X,2027\xff0908,2\r\n",
            # Row faults.
            "short row": _csv_bytes([H, R[:2]]),
            "long row": _csv_bytes([H, R + ["1"]]),
            "trailing comma on a row": _csv_bytes([H]) + b"X,20270908,2,\r\n",
            "blank service_id": _csv_bytes([H, ["", "20270908", "2"]]),
            "service_id padded with spaces": _csv_bytes([H, [" X", "20270908", "2"]]),
            "unterminated quote swallows the rest": _csv_bytes([H]) + b'X,"20270908,2\r\nG,20270909,1\r\n',
            "non-ferry row with an unparseable date": _csv_bytes([H, R, ["BUS", "8/9/2027", "2"]]),
            "non-ferry row with an unknown exception_type": _csv_bytes([H, R, ["BUS", "20270908", "add"]]),
        }
        cal_cases = {
            "calendar.txt duplicate weekday column":
                _csv_bytes([cal_head_dup] + [r + ["0"] for r in self.CAL]),
            "calendar.txt header-only with a renamed column":
                _csv_bytes([["service_code"] + self.CAL_HEAD[1:]]),
            "calendar.txt required column absent":
                _csv_bytes([self.CAL_HEAD[:-1]] + [r[:-1] for r in self.CAL]),
            "calendar.txt zero-byte": b"",
            "calendar.txt non-ferry row with a bad weekday flag":
                _csv_bytes([self.CAL_HEAD] + self.CAL + [["BUS"] + ["y"] * 7 + ["20270901", "20271031"]]),
        }
        cases = [(n, self._zip(cd=b)) for n, b in cd_cases.items()] + \
                [(n, self._zip(cal=b)) for n, b in cal_cases.items()]
        for name, z in cases:
            with self.subTest(name):
                geo = _main_ferry_bake(z)
                self.assertTrue(geo.get("calendar_problems"), name)
                self.assertNotIn("service_dates", geo, name)
                self.assertNotIn("calendar_window", geo, name)
                for key, b in self._boards(geo).items():
                    self.assertEqual((b["status"], b["reason"], b["departures"]),
                                     ("unavailable", "calendar-invalid", []), (name, key))

    def test_h1_valid_calendar_encodings_and_shapes_stay_exact(self):
        """The controls: valid files in every shape GTFS allows still give
        exact "ok" boards, including genuine no-service windows."""
        H, R = self.CD_HEAD, self.REM
        dates_only = [H] + [[sid, (date(2027, 9, 1) + timedelta(days=i)).strftime("%Y%m%d"), "1"]
                            for sid in ("G", "X") for i in range(61)
                            if not (sid == "X" and i == 7)]
        removal_kept, removal_gone = [], ["TX"]
        cases = {
            "canonical": (self._zip(), removal_kept),
            "LF line endings": (self._zip(cd=_csv_bytes([H, R], eol="\n")), removal_kept),
            "UTF-8 BOM": (self._zip(cd=_csv_bytes([H, R], bom=True),
                                    cal=_csv_bytes([self.CAL_HEAD] + self.CAL, bom=True)), removal_kept),
            "every field quoted": (self._zip(cd=b'"service_id","date","exception_type"\r\n'
                                                b'"X","20270908","2"\r\n'), removal_kept),
            "columns in another order": (self._zip(cd=_csv_bytes(
                [["date", "exception_type", "service_id"], ["20270908", "2", "X"]])), removal_kept),
            "extra unknown column": (self._zip(cd=_csv_bytes([H + ["note"], R + ["holiday"]])),
                                     removal_kept),
            "trailing blank lines": (self._zip(cd=_csv_bytes([H, R]) + b"\r\n\r\n"), removal_kept),
            "non-ferry rows present": (self._zip(cd=_csv_bytes([H, R, ["BUS", "20270908", "1"]])),
                                       removal_kept),
            "header-only calendar_dates (valid empty)": (self._zip(cd=_csv_bytes([H])), removal_gone),
            "calendar_dates.txt absent": (self._zip(drop=("calendar_dates.txt",)), removal_gone),
            "calendar_dates only (calendar.txt absent)":
                (self._zip(cd=_csv_bytes(dates_only), drop=("calendar.txt",)), removal_kept),
            "calendar_dates only, calendar.txt header-only (valid empty)":
                (self._zip(cd=_csv_bytes(dates_only), cal=_csv_bytes([self.CAL_HEAD])), removal_kept),
        }
        for name, (z, wed) in cases.items():
            with self.subTest(name):
                geo = _main_ferry_bake(z)
                self.assertNotIn("calendar_problems", geo, name)
                self.assertIn("service_dates", geo, name)
                journey._FG = _fg(geo)
                b = journey.ferry_board("A", datetime(2027, 9, 7, 9, 30, tzinfo=AKL))   # Tue
                self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]),
                                 ("ok", ["TX"]), name)
                b = journey.ferry_board("A", self.WED)
                self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]),
                                 ("ok", wed), name)
                b = journey.ferry_board("A", datetime(2027, 9, 8, 3, 0, tzinfo=AKL))
                self.assertEqual((b["status"], b["departures"]), ("ok", []), name)

    # ---------------------------------------------------------- h2
    REAL_CASES = {
        # The review's exact variants (its variants.py): every original
        # header field and value kept; plus a second exception_type = 1.
        "duplicate": (datetime(2026, 12, 8, 6, tzinfo=AKL), "521-93022-22500-1-fd47073c"),
        # Header-only, service_id renamed, no records.
        "empty-malformed-header": (datetime(2026, 12, 2, 6, tzinfo=AKL), None),
    }

    def _real_variant(self, p, mode):
        import csv
        import io
        import zipfile
        z = zipfile.ZipFile(p)
        cd = list(csv.DictReader(io.StringIO(z.read("calendar_dates.txt").decode("utf-8-sig"))))
        head = ["service_id", "date", "exception_type"]
        if mode == "duplicate":
            data = _csv_bytes([head + ["exception_type"]] + [[r[k] for k in head] + ["1"] for r in cd])
        else:
            data = _csv_bytes([["service_code", "date", "exception_type"]])
        return _OverlayZip(z, {"calendar_dates.txt": data}), cd

    def test_h2_real_feed_review_variants_fail_closed_on_every_surface(self):
        """Real AT GTFS with the review's two broken calendar_dates.txt files:
        8f1570d said "ok" with wrong rows (a removed 06:15 Downtown sailing
        listed on 8 Dec; four rows wrong on 2 Dec). Now unavailable /
        calendar-invalid on the JSON API, agent API and terminal page."""
        p = self._real_zip()
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        page = "/terminal/" + pages.terminal_slug(term["name"])
        oracle = _RawOracle(_zip_rows(p))
        agent_api, ctx = self.agent_ctx()
        for mode, (when, removed_trip) in self.REAL_CASES.items():
            with self.subTest(mode):
                if not (oracle.f0 <= when.date() <= oracle.f1):
                    self.skipTest("review dates outside this feed")
                z, cd = self._real_variant(p, mode)
                self.assertTrue(cd, "the real feed has calendar exceptions")
                if removed_trip:
                    # The intact feed really removes this sailing that day.
                    self.assertFalse(any(removed_trip in ids for ids in oracle.board(term["code"], when).values()))
                self.assertTrue(oracle.board(term["code"], when), "raw feed has sailings then")
                geo = _main_ferry_bake(z)
                self.assertTrue(geo.get("calendar_problems"), mode)
                self.assertNotIn("service_dates", geo, mode)
                journey._FG = _fg(geo)
                with self.at(when):
                    api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
                    html_ = _section(self.c.get(page).text)
                    _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
                self.assertEqual((api["schedule_status"], api["schedule_reason"], api["departures"]),
                                 ("unavailable", "calendar-invalid", []), mode)
                self.assertEqual((ag["data"]["schedule_status"], ag["data"]["departures"]),
                                 ("unavailable", []), mode)
                self.assertIn("no sailing times are shown", html_)
                self.assertNotRegex(visible(strip_asof(html_)), r"\b\d\d:\d\d\b")
                # And every other terminal/time: nothing is built from it.
                for code in sorted(geo["terminals"]):
                    for h in (6, 12, 18):
                        b = journey.ferry_board(code, when.replace(hour=h))
                        self.assertEqual((b["status"], b["reason"], b["departures"]),
                                         ("unavailable", "calendar-invalid", []), (mode, code, h))

    def test_h2_real_feed_valid_files_through_the_byte_reader_are_unchanged(self):
        """Controls on the real feed, through the same byte-level reader:
        the intact zip, its calendar_dates.txt rewritten with CRLF + BOM +
        quoting, and a valid calendar_dates-only rendering all bake exactly
        what the csv.DictReader path bakes for the intact feed."""
        import csv
        import io
        import zipfile
        p = self._real_zip()
        ref = _fg(_bake(_zip_rows(p)))
        self.assertNotIn("calendar_problems", ref)
        z = zipfile.ZipFile(p)
        cal = list(csv.DictReader(io.StringIO(z.read("calendar.txt").decode("utf-8-sig"))))
        cd = list(csv.DictReader(io.StringIO(z.read("calendar_dates.txt").decode("utf-8-sig"))))
        head = ["service_id", "date", "exception_type"]
        b = io.StringIO()
        csv.writer(b, quoting=csv.QUOTE_ALL, lineterminator="\r\n").writerows(
            [head] + [[r[k] for k in head] for r in cd])
        quoted = b"\xef\xbb\xbf" + b.getvalue().encode()
        only = _dates_only(cal, cd)
        variants = {
            "intact zip": _OverlayZip(z),
            "calendar_dates CRLF + BOM + quoted": _OverlayZip(z, {"calendar_dates.txt": quoted}),
        }
        for name, zz in variants.items():
            with self.subTest(name):
                self.assertEqual(_fg(_main_ferry_bake(zz)), ref, name)
        alt = _fg(_main_ferry_bake(_OverlayZip(
            z, {"calendar_dates.txt": _csv_bytes([head] + [[r[k] for k in head] for r in only])},
            drop={"calendar.txt"})))
        self.assertNotIn("calendar_problems", alt)
        days = sorted({r["date"] for r in cd})[:20] or ["20261210"]
        n = 0
        for ds in days:
            for h in (6, 13, 23):
                when = datetime(int(ds[:4]), int(ds[4:6]), int(ds[6:]), h, tzinfo=AKL)
                for code in sorted(ref["terminals"]):
                    journey._FG = ref
                    a = journey.ferry_board(code, when, 100)
                    journey._FG = alt
                    self.assertEqual(a, journey.ferry_board(code, when, 100), (code, when.isoformat()))
                    n += 1
        self.assertGreater(n, 100)

    # ---------------------------------------------------------- h3
    def test_h3_timetables_keep_last_good_on_an_untrustworthy_calendar(self):
        """The same broken calendar_dates.txt also reshapes timetables.json's
        exception grids. A malformed calendar now keeps the last good
        timetables (or none), never a fresh build from the wrong dates; the
        intact feed still builds."""
        import build_static
        p = self._real_zip()
        import csv
        import io

        def run(z):
            out, lastgood = tempfile.mkdtemp(), tempfile.mkdtemp()      # no last-good copy

            def rows(name):
                with z.open(name) as f:
                    yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
            routes = {r["route_id"]: r for r in rows("routes.txt")}
            with patch.object(build_static, "OUT", __import__("pathlib").Path(out)), \
                    patch.dict(os.environ, {"GEO_LASTGOOD_DIR": lastgood}):
                build_static.write_timetables(z, rows, routes)
            return os.path.exists(os.path.join(out, "timetables.json"))
        import zipfile
        self.assertTrue(run(_OverlayZip(zipfile.ZipFile(p))), "intact feed builds timetables")
        for mode in self.REAL_CASES:
            with self.subTest(mode):
                z, _cd = self._real_variant(p, mode)
                self.assertFalse(run(z), mode)


class TestReviewT40b2cbdf(unittest.TestCase):
    """Review t_40b2cbdf of PR #51 at 0dacda7: the calendar reader used
    Python's PERMISSIVE csv grammar. One inserted opening quote before a
    ferry row's exception_type consumed every following physical record
    into that one field: the other services' exceptions vanished, only the
    named service was flagged, 522 real ferry boards changed while still
    "ok", and timetables.json was rebuilt from the damaged file without
    touching last-good. The class here is CSV GRAMMAR / FRAMING (quoting,
    truncation, stray bytes), on calendar.txt and calendar_dates.txt, as
    real file bytes through the production reader; every case must make
    the whole file invalid. The valid controls pass on both heads."""

    INFO = TestReReviewE1046cd2.INFO
    setUp = TestReReviewE1046cd2.setUp
    tearDown = TestReReviewE1046cd2.tearDown
    at = TestReReviewE1046cd2.at
    agent_ctx = TestReReviewE1046cd2.agent_ctx
    _real_zip = TestReviewT8cd0d630._real_zip
    SPEC = TestReviewT8cd0d630.SPEC
    _zip = TestReviewT27f4e5d5._zip
    _boards = TestReviewT27f4e5d5._boards
    CD_HEAD = TestReviewT27f4e5d5.CD_HEAD
    REM = TestReviewT27f4e5d5.REM
    CAL_HEAD = TestReviewT27f4e5d5.CAL_HEAD
    CAL = TestReviewT27f4e5d5.CAL
    WED = TestReviewT27f4e5d5.WED

    H = b"service_id,date,exception_type\r\n"
    CH = b"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\r\n"

    def grammar_cases(self):
        """{name: zip} -- CSV grammar faults. G and X are the ferry
        services; X's 8 Sep removal is what a lost record would drop."""
        H, CH = self.H, self.CH
        cd = {
            # The review's case: the quote opens on a ferry row and consumes
            # the following records (here: X's removal) into one field.
            "unclosed quote before exception_type swallows later records (review case)":
                H + b'G,20270915,"1\r\nX,20270908,2\r\nBUS,20270910,1\r\n',
            "unclosed quote on the last record (end of data inside quotes)":
                H + b'X,20270908,"2\r\n',
            "unclosed quote opening the service_id":
                H + b'"X,20270908,2\r\nG,20270915,1\r\n',
            "stray quote pair spanning records (strict-parse clean)":
                H + b'G,20270915,"1\r\nX,20270908,2\r\nBUS,20270910,2"\r\n',
            "text after a closing quote":
                H + b'X,20270908,"2"x\r\n',
            "literal quote inside an unquoted field":
                H + b'X,20270908,2"\r\n',
            "quoted value with an embedded line break":
                H + b'X,"20270908\r\n",2\r\n',
            "quoted value with an embedded bare CR":
                H + b'X,"2027\r0908",2\r\n',
            "NUL byte in a field":
                H + b'X,20270908,2\x00\r\n',
            "doubled quote inside a quoted field":
                H + b'X,"2027""0908",2\r\n',
            "header with an unclosed quote":
                b'service_id,date,"exception_type\r\nX,20270908,2\r\n',
            "quote inside a header name":
                b'service_id,date,exception_type"\r\nX,20270908,2\r\n',
            "truncated after the last comma (unterminated ferry record)":
                H + b'G,20270915,1\r\nX,20270908,',
            "truncated inside the date":
                H + b'G,20270915,1\r\nX,202709',
            "truncated inside an opened quote":
                H + b'G,20270915,1\r\nX,20270908,"',
            "truncated inside the exception_type of a ferry row":
                H + b'X,20270908,2\r\nG,20270915,',
        }
        cal = {
            "calendar.txt unclosed quote swallows the next service":
                CH + b'G,1,1,1,1,1,1,1,20270901,"20271031\r\nX,1,1,1,1,1,1,1,20270901,20271031\r\n',
            "calendar.txt stray quote pair spanning records":
                CH + b'G,1,1,1,1,1,1,1,20270901,"20271031\r\nX,1,1,1,1,1,1,1,20270901,20271031"\r\n',
            "calendar.txt literal quote in a weekday flag":
                CH + b'G,1,1,1,1,1,1,1,20270901,20271031\r\nX,1,1,"1,1,1,1,1,20270901,20271031\r\n',
            "calendar.txt truncated after the last comma":
                CH + b'G,1,1,1,1,1,1,1,20270901,20271031\r\nX,1,1,1,1,1,1,1,20270901,',
            "calendar.txt truncated inside end_date":
                CH + b'G,1,1,1,1,1,1,1,20270901,20271031\r\nX,1,1,1,1,1,1,1,20270901,2027',
        }
        return {**{n: self._zip(cd=b) for n, b in cd.items()},
                **{n: self._zip(cal=b) for n, b in cal.items()}}

    # ---------------------------------------------------------- i1
    def test_i1_csv_grammar_faults_invalidate_the_whole_calendar(self):
        """Every grammar fault -> EVERY board unavailable/calendar-invalid,
        no rows, nothing baked -- never one service flagged while records
        of other services were silently consumed."""
        for name, z in self.grammar_cases().items():
            with self.subTest(name):
                geo = _main_ferry_bake(z)
                self.assertTrue(geo.get("calendar_problems"), name)
                self.assertNotIn("service_dates", geo, name)
                self.assertNotIn("calendar_window", geo, name)
                for key, b in self._boards(geo).items():
                    self.assertEqual((b["status"], b["reason"], b["departures"]),
                                     ("unavailable", "calendar-invalid", []), (name, key))

    def test_i1_damaged_zip_member_is_unreadable_not_partial(self):
        """A calendar member whose bytes fail the zip CRC (a damaged or
        truncated download) is unreadable -> calendar-invalid, and the
        build does not crash."""
        import zipfile
        src = self._zip()
        names = ["agency.txt", "routes.txt", "trips.txt", "stops.txt", "stop_times.txt",
                 "calendar.txt", "calendar_dates.txt", "feed_info.txt"]
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as out:
            for n in names:
                try:
                    with src.open(n) as f:
                        out.writestr(n, f.read())
                except KeyError:
                    pass
        raw = bytearray(buf.getvalue())
        good = bytes(raw)
        at = raw.find(b"X,20270908,2")
        self.assertGreater(at, 0)
        raw[at + 2] = ord("3")                     # same length, CRC now wrong
        z = zipfile.ZipFile(io.BytesIO(bytes(raw)))
        geo = _main_ferry_bake(z)
        self.assertTrue(geo.get("calendar_problems"))
        for key, b in self._boards(geo).items():
            self.assertEqual((b["status"], b["reason"], b["departures"]),
                             ("unavailable", "calendar-invalid", []), key)
        # The intact zip bytes bake normally.
        geo = _main_ferry_bake(zipfile.ZipFile(io.BytesIO(good)))
        self.assertNotIn("calendar_problems", geo)

    def test_i1_valid_csv_grammar_shapes_stay_exact(self):
        """Controls: grammar GTFS allows -- quoted fields (also a quoted
        comma in a non-ferry service_id), an unterminated but complete last
        record, LF endings with quotes, an empty quoted extra column -- still
        give exact "ok" boards, including genuine no-service windows."""
        H, CH = self.H, self.CH
        cal_ok = CH + b"G,1,1,1,1,1,1,1,20270901,20271031\r\nX,1,1,1,1,1,1,1,20270901,20271031"
        cases = {
            "complete last record without a line ending": self._zip(cd=H + b"X,20270908,2"),
            "every field quoted, quoted comma in a non-ferry service_id":
                self._zip(cd=b'"service_id","date","exception_type"\r\n"X","20270908","2"\r\n'
                             b'"BUS,1","20270908","1"\r\n'),
            "LF endings with quoted fields":
                self._zip(cd=b'service_id,date,exception_type\n"X",20270908,"2"\n'),
            "empty quoted extra column":
                self._zip(cd=b'service_id,date,exception_type,note\r\nX,20270908,2,""\r\n'),
            "calendar.txt complete last record without a line ending": self._zip(cal=cal_ok),
        }
        for name, z in cases.items():
            with self.subTest(name):
                geo = _main_ferry_bake(z)
                self.assertNotIn("calendar_problems", geo, name)
                journey._FG = _fg(geo)
                b = journey.ferry_board("A", datetime(2027, 9, 7, 9, 30, tzinfo=AKL))   # Tue
                self.assertEqual((b["status"], [r["trip_id"] for r in b["departures"]]),
                                 ("ok", ["TX"]), name)
                b = journey.ferry_board("A", self.WED)                                  # removal kept
                self.assertEqual((b["status"], b["departures"]), ("ok", []), name)
                b = journey.ferry_board("A", datetime(2027, 9, 8, 3, 0, tzinfo=AKL))
                self.assertEqual((b["status"], b["departures"]), ("ok", []), name)

    # ---------------------------------------------------------- i2
    def _real_variants(self, p):
        """The review's exact one-byte corruption of the real feed, plus the
        same class in other shapes. Only calendar_dates.txt changes."""
        import csv
        import zipfile
        z = zipfile.ZipFile(p)
        raw = z.read("calendar_dates.txt")
        ferry = {t["service"] for t in _main_ferry_bake(_OverlayZip(z))["trips"].values()}
        lines = raw.splitlines(keepends=True)
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")))
        si, ei = rows[0].index("service_id"), rows[0].index("exception_type")
        self.assertEqual((ei, len(lines)), (len(rows[0]) - 1, len(rows)))
        i = next(i for i, r in enumerate(rows) if i and r[si] in ferry)
        j = next(j for j in range(len(rows) - 1, i, -1) if rows[j][si] not in ferry)
        left, flag = lines[i].rsplit(b",", 1)
        self.assertIn(flag.strip(), (b"1", b"2"))
        self.assertNotIn(b'"', raw)

        def put(*edits):
            ls = list(lines)
            for k, new in edits:
                ls[k] = new
            return b"".join(ls)
        opened = left + b',"' + flag
        body_j = lines[j].rstrip(b"\r\n")
        out = {
            # Review t_40b2cbdf: insert one '"' before exception_type.
            "unclosed-quote": put((i, opened)),
            # Closed again by a stray quote at the end of a later line, so a
            # strict parse alone accepts it; the swallowed records end up as
            # line breaks inside one field.
            "quote-pair": put((i, opened), (j, body_j + b'"' + lines[j][len(body_j):])),
            # Cut short right after that ferry row's last comma.
            "truncated": b"".join(lines[:i]) + left + b",",
        }
        return z, out, i

    def test_i2_real_feed_broken_quoting_fails_closed_everywhere_and_keeps_last_good(self):
        """Real AT GTFS: the review's unclosed quote (0dacda7: 522 boards
        changed, still "ok"; timetables rebuilt with no fallback) and the
        same class as a quote pair and a truncation. Every terminal and
        surface says unavailable / calendar-invalid with no rows, and
        timetables keep the validated last-good copy byte-for-byte (or are
        omitted when there is none)."""
        import build_static
        import csv
        p = self._real_zip()
        term = next(t for t in pages.ferry_terminals() if t["name"] == "Ferry Terminal - Downtown")
        page = "/terminal/" + pages.terminal_slug(term["name"])
        when = datetime(2026, 12, 2, 6, tzinfo=AKL)
        oracle = _RawOracle(_zip_rows(p))
        if not (oracle.f0 <= when.date() <= oracle.f1):
            self.skipTest("review date outside this feed")
        self.assertTrue(oracle.board(term["code"], when), "raw feed has sailings then")
        agent_api, ctx = self.agent_ctx()
        z, variants, _i = self._real_variants(p)

        def timetables(zz, lastgood):
            out = tempfile.mkdtemp()

            def rows(name):
                with zz.open(name) as f:
                    yield from csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
            routes = {r["route_id"]: r for r in rows("routes.txt")}
            with patch.object(build_static, "OUT", __import__("pathlib").Path(out)), \
                    patch.dict(os.environ, {"GEO_LASTGOOD_DIR": lastgood}):
                build_static.write_timetables(zz, rows, routes)
            tt, fb = (os.path.join(out, n) for n in ("timetables.json", "timetables_fallback.json"))
            res: list = [None, None]
            if os.path.exists(tt):
                with open(tt, "rb") as f:
                    res[0] = f.read()
            if os.path.exists(fb):
                with open(fb) as f:
                    res[1] = json.load(f)
            return tuple(res)
        good_tt, good_fb = timetables(_OverlayZip(z), tempfile.mkdtemp())
        self.assertTrue(good_tt)
        self.assertIsNone(good_fb)
        lastgood = tempfile.mkdtemp()
        # A last-good copy distinguishable from a fresh build of the variant.
        lg = json.loads(good_tt)
        lg["_lastgood_marker"] = True
        with open(os.path.join(lastgood, "timetables.json"), "w") as f:
            json.dump(lg, f)
        with open(os.path.join(lastgood, "timetables.json"), "rb") as f:
            lg_bytes = f.read()
        for mode, data in variants.items():
            with self.subTest(mode):
                zz = _OverlayZip(z, {"calendar_dates.txt": data})
                geo = _main_ferry_bake(zz)
                self.assertTrue(geo.get("calendar_problems"), mode)
                self.assertNotIn("service_dates", geo, mode)
                journey._FG = _fg(geo)
                with self.at(when):
                    api = self.c.get("/api/ferry/departures", params={"terminal": term["code"]}).json()
                    html_ = _section(self.c.get(page).text)
                    _code, ag = asyncio.run(agent_api.ferry_departures(ctx, term["code"], 8))
                self.assertEqual((api["schedule_status"], api["schedule_reason"], api["departures"]),
                                 ("unavailable", "calendar-invalid", []), mode)
                self.assertEqual((ag["data"]["schedule_status"], ag["data"]["departures"]),
                                 ("unavailable", []), mode)
                self.assertIn("no sailing times are shown", html_)
                self.assertNotRegex(visible(strip_asof(html_)), r"\b\d\d:\d\d\b")
                for code in sorted(geo["terminals"]):
                    for h in (6, 12, 18):
                        b = journey.ferry_board(code, when.replace(hour=h))
                        self.assertEqual((b["status"], b["reason"], b["departures"]),
                                         ("unavailable", "calendar-invalid", []), (mode, code, h))
                # Timetables: no cache -> omitted; validated cache -> kept exactly.
                tt, fb = timetables(zz, tempfile.mkdtemp())
                self.assertEqual((tt, fb), (None, None), mode)
                tt, fb = timetables(zz, lastgood)
                self.assertEqual(tt, lg_bytes, mode)
                self.assertTrue(fb and fb["fallback"], mode)
                self.assertTrue(any("calendar invalid" in q for q in fb["problems"]), (mode, fb))


class TestDepartureAsOf(unittest.TestCase):
    """Station and terminal boards carry the Auckland time they were built.

    An AI assistant read a saved morning copy of /station/glen-eden in the
    evening and could only guess it was stale. With a time on the board, any
    reader of a saved copy can tell how old it is.
    """

    def test_rail_board_shows_auckland_time_from_aware_datetime(self):
        utc = datetime(2026, 12, 14, 6, 13, 30, tzinfo=timezone.utc)  # 19:13 NZDT
        html_ = "\n".join(pages._departure_html([], "at-live", as_of=utc,
                                                live_href="/?station=glen-eden"))
        self.assertIn('<time datetime="2026-12-14T19:13:30+13:00">', html_)
        out = visible(html_)
        self.assertIn("Departures as of 19:13 NZDT, Monday 14 December 2026", out)
        self.assertIn('href="/?station=glen-eden"', html_)
        self.assertIn('href="/llms.txt"', html_)
        # Before the rows, so a truncated copy still carries the time.
        self.assertLess(html_.index("Departures as of"), html_.index("No upcoming departures"))

    def test_winter_time_is_nzst(self):
        out = visible("\n".join(pages._departure_html(
            [], "timetable", as_of="2027-06-04T11:30:00+00:00")))
        self.assertIn("Departures as of 23:30 NZST, Friday 4 June 2027", out)

    def test_missing_or_bad_as_of_falls_back_to_now_not_utc_or_crash(self):
        fixed = datetime(2026, 12, 14, 19, 5, tzinfo=AKL)
        with patch.object(journey, "akl_now", return_value=fixed):
            for bad in (None, "not a time", "2026-12-14T08:00:00", 12345):
                out = visible("\n".join(pages._departure_html([], "at-live", as_of=bad)))
                self.assertIn("Departures as of 19:05 NZDT, Monday 14 December 2026", out, bad)

    def test_station_page_carries_time_and_station_live_link(self):
        st = pages.station_by_slug("glen-eden")
        self.assertIsNotNone(st)
        when = datetime(2026, 12, 14, 7, 40, tzinfo=AKL)
        html_ = pages.station_page(st, {}, {}, departures=[], departure_source="at-live",
                                   as_of=when)
        self.assertIn("Departures as of 07:40 NZDT, Monday 14 December 2026", visible(html_))
        self.assertIn('2026-12-14T07:40:00+13:00', html_)
        self.assertEqual(html_.count('class="sub asof"'), 1)

    def test_terminal_board_uses_its_own_clock_and_map_link(self):
        board = {"status": "ok", "now": "2026-12-14T19:08:21.809457+13:00", "departures": []}
        html_ = "\n".join(pages._ferry_departure_html([], board, "current",
                                                      live_href="/?ferry=x"))
        out = visible(html_)
        self.assertIn("Departures as of 19:08 NZDT, Monday 14 December 2026", out)
        self.assertIn("open the live map", out)
        self.assertNotIn("open live departures", out)  # ferries have no live board
        # Unavailable board still says when it was checked.
        board_u = {"status": "unavailable", "note": "Calendar missing.", "now": board["now"]}
        self.assertIn("Departures as of 19:08 NZDT",
                      visible("\n".join(pages._ferry_departure_html([], board_u))))

    def test_live_station_route_renders_current_time(self):
        fixed = datetime(2026, 12, 14, 19, 13, tzinfo=AKL)

        async def deps(name, checked):
            return [], "at-live"

        async def no_alerts():
            return None
        with patch.object(journey, "akl_now", return_value=fixed), \
                patch.object(server, "_station_departures", deps), \
                patch.object(server, "_station_alerts", no_alerts):
            r = TestClient(server.app).get("/station/glen-eden")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Departures as of 19:13 NZDT, Monday 14 December 2026", visible(r.text))


class TestNextTxt(unittest.TestCase):
    """Keyless plain-text boards for assistants that browse without a key.

    An assistant answered from a search engine's saved copy of a station page
    and could not use the keyed agent API, so it could only say the times
    were old. next.txt gives it current times it can fetch directly.
    """
    FIXED = datetime(2026, 12, 15, 6, 33, 5, tzinfo=AKL)
    DEPS = [
        {"dep": "06:41", "dest": "Swanson", "route": "WEST", "platform": "2", "live": True,
         "scheduled": "06:39"},
        {"dep": "06:52", "dest": "Manukau", "route": "EAST", "platform": "1", "live": False},
        {"dep": "07:02", "dest": "Swanson", "route": "WEST", "platform": "2", "cancelled": True},
    ]

    def _get(self, path, deps=None, source="at-live"):
        async def fake(name, checked):
            self.asked = name
            return (self.DEPS if deps is None else deps), source
        with patch.object(journey, "akl_now", return_value=self.FIXED), \
                patch.object(server, "_station_departures", fake), \
                patch.object(server, "_cancellations_checked", return_value=True):
            return TestClient(server.app, follow_redirects=False).get(path)

    def test_station_text_is_fresh_keyless_and_timestamped(self):
        r = self._get("/station/glen-eden/next.txt")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.headers["content-type"].startswith("text/plain"))
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertEqual(r.headers.get("x-robots-tag"), "noindex")
        self.assertEqual(self.asked, "Glen Eden")
        b = r.text
        self.assertIn("# Next trains from Glen Eden station, Auckland", b)
        self.assertIn("As of: 06:33 NZDT, Tuesday 15 December 2026 "
                      "(2026-12-15T06:33:05+13:00, 2026-12-14T17:33:05Z)", b)
        self.assertIn("you are reading a saved copy: fetch this URL again", b)
        self.assertIn("https://hoki.co.nz/?station=glen-eden", b)
        self.assertIn("- 06:41 | to Swanson", b)
        self.assertIn("platform 2 | live: expected, about 2 min late (scheduled 06:39)", b)
        self.assertIn("- 06:52 | to Manukau", b)
        self.assertIn("scheduled time, not tracked", b)
        self.assertIn("- 07:02 | to Swanson", b)
        self.assertIn("CANCELLED by AT", b)
        self.assertIn("Contains data from Auckland Transport", b)
        self.assertNotRegex(b, r"</?(a|p|li|ul|span|strong|time|h[1-6])\b")  # plain text, no HTML markup

    def test_timetable_fallback_never_claims_live(self):
        r = self._get("/station/glen-eden/next.txt", source="timetable")
        self.assertIn("Source: published timetable", r.text)
        self.assertNotIn("live: expected", r.text)
        self.assertIn("scheduled (timetable)", r.text)

    def test_empty_board_says_so(self):
        r = self._get("/station/glen-eden/next.txt", deps=[])
        self.assertIn("No upcoming departures are available right now.", r.text)

    def test_unknown_station_lists_valid_names(self):
        r = self._get("/station/not-a-station/next.txt")
        self.assertEqual(r.status_code, 404)
        self.assertIn("glen-eden", r.text)
        self.assertIn("no-store", r.headers["cache-control"])

    def test_alias_redirects_to_text_board(self):
        alias, target = next(iter(pages.ALIASES.items()))
        r = self._get(f"/station/{alias}/next.txt")
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r.headers["location"], f"/station/{target}/next.txt")

    def test_station_page_links_text_board(self):
        async def no_alerts():
            return None
        with patch.object(server, "_station_alerts", no_alerts):
            r = self._get("/station/glen-eden")
        self.assertIn('href="/station/glen-eden/next.txt"', r.text)
        self.assertIn('href="/llms.txt"', r.text)
        self.assertEqual(len(re.findall(r"Departures as of", r.text)), 1)

    def test_terminal_text_board(self):
        t = pages.ferry_terminals()[0]
        slug = pages.terminal_slug(t["name"])
        with patch.object(journey, "akl_now", return_value=self.FIXED):
            r = TestClient(server.app).get(f"/terminal/{slug}/next.txt")
            page = TestClient(server.app).get(f"/terminal/{slug}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("no-store", r.headers["cache-control"])
        self.assertIn("As of: 06:33 NZDT, Tuesday 15 December 2026", r.text)
        self.assertIn("Next ferries from", r.text)
        self.assertNotIn("Ferry Terminal - ", r.text.splitlines()[0])
        self.assertIn(f'href="/terminal/{slug}/next.txt"', page.text)
        self.assertEqual(TestClient(server.app).get("/terminal/nope/next.txt").status_code, 404)

    def test_unavailable_ferry_board_gives_no_times(self):
        t = pages.ferry_terminals()[0]
        board = {"status": "unavailable", "note": "Calendar missing.",
                 "now": self.FIXED.isoformat(), "departures": [{"dep": "07:00"}]}
        out = pages.terminal_next_text(t, board)
        self.assertIn("Calendar missing.", out)
        self.assertNotIn("07:00", out)

    def test_robots_lets_agents_reach_documented_urls(self):
        body = TestClient(server.app).get("/robots.txt").text
        self.assertIn("Allow: /api/agent/", body)
        self.assertIn("Allow: /llms.txt", body)
        self.assertIn("Disallow: /api/", body)  # the map's own API stays out
        # Longest-match rule (RFC 9309): /api/agent/ beats /api/.
        self.assertGreater(len("/api/agent/"), len("/api/"))

    def test_llms_txt_documents_keyless_boards_and_is_not_stale(self):
        body = TestClient(server.app).get("/llms.txt").text
        self.assertIn("/station/<station>/next.txt", body)
        self.assertIn("/station/glen-eden/next.txt", body)
        self.assertIn("do not answer from a search result", body)
        self.assertNotIn("It stays off", body)


class TestPrivacyAndPublicMcp(unittest.TestCase):
    """App directories require a privacy policy URL and a keyless MCP server."""

    def test_privacy_page(self):
        r = TestClient(server.app).get("/privacy")
        self.assertEqual(r.status_code, 200)
        b = r.text
        self.assertIn('<link rel="canonical" href="https://hoki.co.nz/privacy">', b)
        for fact in ("access log", "Cloudflare", "Esri", "salted hash", "30 days",
                     "90 days", "MCP endpoint need no account", "uses no third-party analytics"):
            self.assertIn(fact, re.sub(r"\s+", " ", b), fact)
        self.assertIn("not affiliated with Auckland Transport", re.sub(r"\s+", " ", b))
        self.assertEqual(TestClient(server.app).head("/privacy").status_code, 200)

    def test_privacy_linked_and_in_sitemap(self):
        c = TestClient(server.app)
        self.assertIn('href="/privacy"', c.get("/timetables").text)
        self.assertIn("<loc>https://hoki.co.nz/privacy</loc>", c.get("/sitemap.xml").text)

    def test_public_mcp_on_real_app_stores_no_raw_ip(self):
        import sqlite3, tempfile, auth, pathlib
        tmp = pathlib.Path(tempfile.mkdtemp()) / "state.db"
        with patch.object(auth, "DB_PATH", tmp):
            auth.init_db()
            self._public_call()
            with sqlite3.connect(tmp) as db:
                buckets = [b for (b,) in db.execute("SELECT bucket FROM fleet_rate_limit")]
        self.assertTrue(any(b.startswith("agent-pub-ip:") for b in buckets), buckets)
        self.assertFalse(any("203.0.113" in b for b in buckets), "raw IP stored")

    def _public_call(self):
        c = TestClient(server.app)
        h = {"Accept": "application/json", "CF-Connecting-IP": "203.0.113.77"}
        r = c.post("/api/agent/public/mcp", headers=h, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "list_stations", "arguments": {}}})
        self.assertEqual(r.status_code, 200)
        names = {s["name"] for s in r.json()["result"]["structuredContent"]["data"]["stations"]}
        self.assertIn("Glen Eden", names)
        key = server._bucket("203.0.113.77")
        self.assertNotIn("203.0.113", key)
        self.assertEqual(len(key), 32)


class TestSitemapStable(unittest.TestCase):
    def test_same_urls_and_terminals_present(self):
        c = TestClient(server.app)
        locs = re.findall(r"<loc>([^<]+)</loc>", c.get("/sitemap.xml").text)
        self.assertEqual(len(locs), len(set(locs)))
        for t in pages.ferry_terminals():
            self.assertIn(f"https://hoki.co.nz/terminal/{pages.terminal_slug(t['name'])}", locs)
        # No parameter or fragment URLs ever enter the sitemap.
        self.assertFalse([u for u in locs if "?" in u or "#" in u])


if __name__ == "__main__":
    unittest.main(verbosity=2)
