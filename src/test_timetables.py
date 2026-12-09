#!/usr/bin/env python3
"""Timetable builder + timetable page tests on a small GTFS fixture.

The builder (src/timetable_build.py) is a pure function over GTFS rows, so
the fixture is plain dicts: one rail route, three stations, weekday /
Saturday / Sunday services, both directions, an express that skips the
middle station, and a public holiday where calendar_dates REMOVES the
weekday service and ADDS the Sunday one. Then the pages are rendered from
the built file (TIMETABLES_JSON) to check the grid, the escaping, the
exception note and the staleness guard.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="test_tt_")
os.environ.setdefault("FEEDBACK_DB", os.path.join(_tmp, "feedback.db"))
os.environ.setdefault("ARCHIVE_DB", "off")

import timetable_build as tb  # noqa: E402

MON = date(2027, 2, 1)            # a Monday
HOLIDAY = MON + timedelta(days=9)  # Wednesday of week 2
END = MON + timedelta(days=27)


def _ymd(d):
    return d.strftime("%Y%m%d")


def fixture(route_code="S-C", bad_name=False) -> dict[str, Any]:
    names = {"A": "Alpha Train Station 1", "B": "Bravo Train Station 2",
             "C": "Charlie Train Station 1"}
    if bad_name:
        names["B"] = "Bravo<script>x</script> Train Station"
    stops_all = {k: {"stop_id": k, "stop_name": v, "parent_station": ""} for k, v in names.items()}
    routes = {"R1": {"route_id": "R1", "route_type": "2", "route_short_name": route_code,
                     "agency_id": "AT"}}
    flags = {"WK": "1111100", "SAT": "0000010", "SUN": "0000001"}
    calendar = [dict({"service_id": s, "start_date": _ymd(MON), "end_date": _ymd(END)},
                     **{tb.DAYS[i]: f for i, f in enumerate(bits)})
                for s, bits in flags.items()]
    calendar_dates = [{"service_id": "WK", "date": _ymd(HOLIDAY), "exception_type": "2"},
                      {"service_id": "SUN", "date": _ymd(HOLIDAY), "exception_type": "1"}]
    trips, stop_times = [], []

    def trip(tid, svc, did, calls):
        trips.append({"trip_id": tid, "route_id": "R1", "service_id": svc, "direction_id": did})
        for i, (sid, hhmm) in enumerate(calls, 1):
            stop_times.append({"trip_id": tid, "stop_id": sid, "stop_sequence": str(i),
                               "departure_time": hhmm + ":00", "arrival_time": hhmm + ":00"})

    trip("wk1", "WK", "0", [("A", "07:00"), ("B", "07:10"), ("C", "07:20")])
    trip("wk2", "WK", "0", [("A", "09:00"), ("C", "09:15")])            # express, skips B
    trip("wk3", "WK", "1", [("C", "08:00"), ("B", "08:10"), ("A", "08:20")])
    trip("wk4", "WK", "1", [("C", "24:30"), ("B", "24:40"), ("A", "24:50")])  # past midnight
    trip("sa1", "SAT", "0", [("A", "10:00"), ("B", "10:10"), ("C", "10:20")])
    trip("sa2", "SAT", "1", [("C", "11:00"), ("B", "11:10"), ("A", "11:20")])
    trip("su1", "SUN", "0", [("A", "12:00"), ("B", "12:12"), ("C", "12:24")])
    trip("su2", "SUN", "1", [("C", "13:00"), ("B", "13:12"), ("A", "13:24")])
    return dict(routes=routes, trips=trips, stop_times=iter(stop_times), stops_all=stops_all,
                calendar=calendar, calendar_dates=calendar_dates,
                feed_info={"feed_version": "FIXTURE_V1", "feed_start_date": _ymd(MON),
                           "feed_end_date": _ymd(END)},
                agencies={"AT": {"agency_name": "AT Metro"}}, today=MON)


class TestBuilder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tt = tb.build_timetables(**fixture())
        cls.e = cls.tt["rail"]["S-C"]

    def test_version_and_range(self):
        self.assertEqual(self.tt["version"], "FIXTURE_V1")
        self.assertEqual(self.tt["feed_start"], MON.isoformat())
        self.assertEqual(self.tt["feed_end"], END.isoformat())
        self.assertEqual(self.tt["built"], MON.isoformat())

    def test_day_types(self):
        g = self.e["groups"]
        self.assertEqual([x["days"] for x in g], [[0, 1, 2, 3, 4], [5], [6]])
        self.assertEqual([x["slug"] for x in g], ["weekdays", "saturday", "sunday"])

    def test_both_directions(self):
        dirs = self.e["dirs"]
        self.assertEqual(len(dirs), 2)
        self.assertEqual([d["slug"] for d in dirs], ["alpha-to-charlie", "charlie-to-alpha"])
        self.assertEqual(dirs[0]["names"], ["Alpha", "Bravo", "Charlie"])
        self.assertEqual(dirs[1]["names"], ["Charlie", "Bravo", "Alpha"])

    def test_grid_rows(self):
        import timetables as tt
        d0, d1 = self.e["dirs"]
        self.assertEqual(sorted(tt.rows(d0, 0)), [[420, 430, 440], [540, None, 555]])
        self.assertEqual(tt.rows(d0, 1), [[600, 610, 620]])
        self.assertEqual(tt.rows(d0, 2), [[720, 732, 744]])
        self.assertEqual(sorted(tt.rows(d1, 0)), [[480, 490, 500], [1470, 1480, 1490]])
        self.assertEqual(tt.fmt(1470), "00:30")

    def test_calendar_dates_removal_is_an_exception(self):
        # The holiday is a Wednesday whose weekday service was removed and
        # Sunday service added: the weekday group stays Mon-Fri (modal), and
        # the date is recorded as running the Sunday timetable.
        self.assertIn([HOLIDAY.isoformat(), "sunday"], self.e["exceptions"])
        self.assertEqual(len(self.e["exceptions"]), 1)

    def test_removal_only_means_no_service(self):
        f = fixture()
        f["calendar_dates"] = f["calendar_dates"][:1]       # removal, no addition
        e = tb.build_timetables(**f)["rail"]["S-C"]
        self.assertEqual(e["exceptions"], [[HOLIDAY.isoformat(), "none"]])

    def test_compact(self):
        raw = json.dumps(self.tt, separators=(",", ":"))
        self.assertLess(len(raw), 3000)

    def test_sanity(self):
        probs = tb.sanity_problems(self.tt)
        self.assertTrue(any("E-W" in p for p in probs))     # fixture is too small for prod
        self.assertTrue(any("ferry" in p for p in probs))


class TestPages(unittest.TestCase):
    """Render the real page functions against a fixture file."""

    @classmethod
    def setUpClass(cls):
        import pages
        cls.pages = pages
        cls.slug = next(s for s, m in pages.LINES.items() if "S-C" in m["routes"])
        built = tb.build_timetables(**fixture(bad_name=True))
        path = os.path.join(_tmp, "tt.json")
        with open(path, "w") as fh:
            json.dump(built, fh)
        os.environ["TIMETABLES_JSON"] = path
        pages.tt.reset()
        cls._today = pages._today
        pages._today = lambda: MON

    @classmethod
    def tearDownClass(cls):
        cls.pages._today = cls._today
        os.environ.pop("TIMETABLES_JSON", None)
        cls.pages.tt.reset()

    def test_line_grid_page(self):
        html = self.pages.line_timetable_page(self.slug, "alpha-to-charlie", "weekdays")
        self.assertIsNotNone(html)
        self.assertIn("<td>07:00</td>", html)
        self.assertIn('<td class="x">&ndash;</td>', html)            # express skips Bravo
        self.assertIn("FIXTURE_V1", html)
        self.assertIn("Scheduled times", html)
        self.assertIn("not real-time", html)
        self.assertNotIn("<script>x", html)                           # esc()
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("runs the", html)                               # holiday note
        self.assertIn(f'href="/line/{self.slug}/timetable/charlie-to-alpha/weekdays"', html)
        self.assertIn(f'rel="canonical" href="https://hoki.co.nz/line/{self.slug}/timetable/alpha-to-charlie/weekdays"', html)
        # ItemList lists station PAGES; fixture stations have none (checked
        # on the real feed in test_seo).
        for ld in ('"@type":"WebPage"', '"@type":"BreadcrumbList"'):
            self.assertIn(ld, html)

    def test_unknown_variant(self):
        self.assertIsNone(self.pages.line_timetable_page(self.slug, "nowhere", "weekdays"))
        self.assertIsNone(self.pages.line_timetable_page(self.slug, "alpha-to-charlie", "tuesday"))

    def test_stale_guard_hides_times(self):
        self.pages._today = lambda: END + timedelta(days=1)
        try:
            html = self.pages.line_timetable_page(self.slug, "alpha-to-charlie", "weekdays")
        finally:
            self.pages._today = lambda: MON
        self.assertIn("may be out of date", html)
        self.assertNotIn("<table", html)
        self.assertNotIn("<td>07:00</td>", html)

    def test_urls_and_sitemap(self):
        urls = self.pages.timetable_urls()
        self.assertIn("/timetables", urls)
        self.assertIn(f"/line/{self.slug}/timetable/alpha-to-charlie/saturday", urls)
        sm = self.pages.sitemap()
        self.assertIn(f"/line/{self.slug}/timetable/charlie-to-alpha/sunday</loc>"
                      f"<lastmod>{MON.isoformat()}</lastmod>", sm)

    def test_missing_file_degrades(self):
        os.environ["TIMETABLES_JSON"] = os.path.join(_tmp, "missing.json")
        self.pages.tt.reset()
        try:
            self.assertIn("not available", self.pages.timetables_index())
            self.assertIsNone(self.pages.line_timetable_page(self.slug, "alpha-to-charlie", "weekdays"))
            self.assertNotIn("/timetable/", self.pages.sitemap())
        finally:
            os.environ["TIMETABLES_JSON"] = os.path.join(_tmp, "tt.json")
            self.pages.tt.reset()


if __name__ == "__main__":
    unittest.main(verbosity=2)
