#!/usr/bin/env python3
"""Discovery-content contracts (t_1867fddf): ferry terminal pages, station
delays/alerts/cancellations, rider-report copy, City Rail Link and line-name
copy, and the ferry board's service-day filter. Positive AND negative cases.

Deterministic where it matters: the ferry day filter runs on a synthetic
timetable + geometry; page tests use the real baked output (CI builds it with
build_static.py first) but assert relationships, not specific times.
"""
import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone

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
                                                 "service_dates", "calendar_window")}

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
            server.STATE["data"] = {"ferries": [{"trip_id": "T_WKV"}]}    # not running today
            server._mark_ferry_live([row])
            self.assertFalse(row.get("live"))
            server.STATE["data"] = {"ferries": [{"trip_id": "T_WK2"}]}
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
        self.assertNotRegex(visible(sec), r"\b\d\d:\d\d\b")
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
            server.STATE["data"] = {"cancellations": {deps[0]["trip_id"]: {"cancelled": True}}}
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
