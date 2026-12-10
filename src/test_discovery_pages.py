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
from datetime import datetime, timedelta, timezone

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

    def test_sailing_summary_matches_the_timetable_grid(self):
        # Every count/first/last on the summary must be recomputable from the
        # same route grid, counting only rows that leave this terminal.
        checked = 0
        for t in self.terms:
            sailings, _arr = pages._terminal_sailings(t["code"])
            for s in sailings:
                e = s["route"]
                for g in s["groups"]:
                    gi = tt.group_index(e, g["g"]["slug"])
                    times = []
                    for d in e["dirs"]:
                        for i, code in enumerate(d["slots"]):
                            if code != t["code"]:
                                continue
                            for r in tt.rows(d, gi):
                                if r[i] is not None and any(x is not None for x in r[i + 1:]):
                                    times.append(r[i])
                    self.assertEqual(g["n"], len(times), (t["name"], e["name"], g["g"]["slug"]))
                    self.assertEqual((g["first"], g["last"]), (min(times), max(times)))
                    # A loop back to this terminal is not a destination.
                    self.assertNotIn(t["code"], [c for c, _n in g["dests"]])
                    checked += 1
        self.assertGreater(checked, 20)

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
        orig = pages._today
        end = tt.parse(tt.data()["feed_end"])
        win = tt.parse((tt.data().get("window") or [None, None])[-1] or "")
        last = max(x for x in (end, win) if x)
        pages._today = lambda: last + timedelta(days=1)
        try:
            text = self.page(t)
        finally:
            pages._today = orig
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


class TestFerryDayFilter(unittest.TestCase):
    """Synthetic timetable + geometry: exact, independent of AT's feed."""

    def setUp(self):
        self.tdir = tempfile.mkdtemp(prefix="tt_")
        doc = {"version": "t", "feed_start": "2026-12-01", "feed_end": "2027-01-31",
               "built": "2026-12-01", "window": ["2026-12-01", "2027-01-31"], "rail": {},
               "ferry": {"TST": {
                   "name": "Aport – Bport", "slug": "aport-bport", "agency": "Op",
                   "groups": [{"days": [0, 1, 2, 3], "label": "Mon–Thu", "slug": "mon-thu",
                               "long": "Mon to Thu"},
                              {"days": [4], "label": "Friday", "slug": "friday",
                               "long": "Friday"}],
                   "exceptions": [["2026-12-24", "none"], ["2026-12-23", "friday"],
                                  ["2026-12-22", "other"]],
                   "minor_variants": False,
                   "dirs": [{"slots": ["A", "B"], "names": ["Aport", "Bport"],
                             "profiles": [[0, 10]],
                             "trips": [[600, 0, 1], [640, 0, 2]],
                             "from": "Aport", "to": "Bport", "slug": "a-b", "id": "0"}]}}}
        p = os.path.join(self.tdir, "timetables.json")
        with open(p, "w") as f:
            json.dump(doc, f)
        self.old_env = os.environ.get("TIMETABLES_JSON")
        os.environ["TIMETABLES_JSON"] = p
        tt.reset()
        self.old_fg = journey._FG
        trips = {"T1": {"route": "TST", "dest": "Bport", "calls": [["a1", 36000], ["b1", 36600]]},
                 "T3": {"route": "TST", "dest": "Bport", "calls": [["a1", 36000], ["b1", 36600]]},
                 "T2": {"route": "TST", "dest": "Bport", "calls": [["a1", 38400], ["b1", 39000]]},
                 "U1": {"route": "ZZZ", "dest": "Bport", "calls": [["a1", 37200], ["b1", 37800]]}}
        journey._FG = {"terminals": {"A": {"name": "Aport", "lat": 0, "lon": 0, "piers": ["a1"]}},
                       "stops": {"a1": {"name": "Aport 1"}, "b1": {"name": "Bport 1"}},
                       "trips": trips}

    def tearDown(self):
        journey._FG = self.old_fg
        if self.old_env is None:
            os.environ.pop("TIMETABLES_JSON", None)
        else:
            os.environ["TIMETABLES_JSON"] = self.old_env
        tt.reset()

    def deps(self, y, m, d, hh=9):
        return journey.ferry_departures_at("A", datetime(y, m, d, hh, 0, tzinfo=NZ), 12)

    def times(self, deps):
        return [(x["dep"], x["route"]) for x in deps]

    def test_weekday_groups(self):
        # Thu: the 10:00 sailing only (+ unknown route, unfiltered).
        self.assertEqual(self.times(self.deps(2026, 12, 10)), [("10:00", "TST"), ("10:20", "ZZZ")])
        # Fri: the 10:40 sailing only -- NOT the Mon-Thu 10:00.
        self.assertEqual(self.times(self.deps(2026, 12, 11)), [("10:20", "ZZZ"), ("10:40", "TST")])
        # Sat: no group runs TST on Saturdays.
        self.assertEqual(self.times(self.deps(2026, 12, 12)), [("10:20", "ZZZ")])

    def test_exceptions(self):
        self.assertEqual(self.times(self.deps(2026, 12, 23)), [("10:20", "ZZZ"), ("10:40", "TST")])
        self.assertEqual(self.times(self.deps(2026, 12, 24)), [("10:20", "ZZZ")])
        # 'other' = cannot tell: keep every variant rather than guess.
        self.assertEqual(self.times(self.deps(2026, 12, 22)),
                         [("10:00", "TST"), ("10:20", "ZZZ"), ("10:40", "TST")])

    def test_outside_feed_is_unfiltered(self):
        self.assertEqual(self.times(self.deps(2027, 3, 4)),
                         [("10:00", "TST"), ("10:20", "ZZZ"), ("10:40", "TST")])

    def test_same_sailing_variants_collapse_keeping_ids(self):
        rows = self.deps(2026, 12, 10)
        ten = [r for r in rows if r["dep"] == "10:00"]
        self.assertEqual(len(ten), 1)
        self.assertEqual(sorted(ten[0]["trip_ids"]), ["T1", "T3"])
        # A live vessel on the second variant still marks the row live.
        old = server.STATE.get("data")
        server.STATE["data"] = {"ferries": [{"trip_id": "T3"}]}
        try:
            server._mark_ferry_live(ten)
        finally:
            server.STATE["data"] = old
        self.assertTrue(ten[0].get("live"))
        self.assertEqual(ten[0]["trip_id"], "T3")

    def test_no_timetable_is_unfiltered(self):
        os.environ["TIMETABLES_JSON"] = os.path.join(self.tdir, "missing.json")
        tt.reset()
        self.assertEqual(len(self.deps(2026, 12, 12)), 3)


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
        self.assertIn("about 3 min late (scheduled 08:02)", live_html)
        self.assertIn("scheduled time, not tracked", live_html)
        tt_html = "\n".join(pages._departure_html(
            [{"dep": "08:10", "dest": "Swanson", "route": "E-W", "cancelled": True},
             {"dep": "08:20", "dest": "Swanson", "route": "E-W"}], "timetable"))
        self.assertIn("cancelled by AT", tt_html)
        self.assertIn("do not show delays", tt_html)
        # Negative: a timetable board never claims lateness or tracking.
        self.assertNotIn(" late", tt_html)
        self.assertNotIn("not tracked", tt_html)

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
