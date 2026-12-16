#!/usr/bin/env python3
"""/delays: network delay board and the archive's on-time share."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="test_delays_")
os.environ["FEEDBACK_DB"] = os.path.join(_tmp, "feedback.db")
os.environ["ARCHIVE_DB"] = "off"
os.environ["ORDER_LATCH"] = os.path.join(_tmp, "order_latch.json")
os.environ["TRAINS_CACHE"] = os.path.join(_tmp, "last_trains.json")
from fastapi.testclient import TestClient  # noqa: E402
import archive  # noqa: E402
import feedback  # noqa: E402
feedback.init_db()
import journey  # noqa: E402
import live  # noqa: E402
import pages  # noqa: E402
import server  # noqa: E402


def _train(trip, route, delay, unit, dest="Swanson", frm="Newmarket", to="Remuera", in_service=True):
    return {"trip_id": trip, "route": route, "delay_s": delay, "unit": unit, "dest": dest,
            "from": frm, "to": to, "in_service": in_service}


def _snapshot(stale=False, age=0):
    today = journey.akl_now().strftime("%Y%m%d")
    rail_trip = next(iter(live.GEO["trips"]))
    return {
        "ts": int(time.time()) - age, "stale": stale,
        "trains": [
            _train("T1", "E-W", 420, "AMP 1"), _train("T1", "E-W", 420, "AMP 2"),  # one 6-car
            _train("T2", "S-C", 150, "AMP 3", dest="Pukekohe"),
            _train("T3", "O-W", 60, "AMP 4"),
            _train("T4", "S-C", 900, "AMP 5", in_service=False),   # not in service
            _train("T5", "E-W", None, "AMP 6"),                    # no live time
        ],
        "cancellations": {
            rail_trip: {"cancelled": True, "skipped": [], "route_id": "S-C-201",
                        "start_time": "07:15:00", "start_date": today},
            "BUS1": {"cancelled": True, "skipped": [], "route_id": "70-202",
                     "start_time": "08:00:00", "start_date": today},
            "OLD": {"cancelled": True, "skipped": [], "route_id": "E-W-201",
                    "start_time": "09:00:00", "start_date": "20200101"},
        },
    }


class TestDelaysPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = TestClient(server.app)

    def tearDown(self):
        server.STATE.pop("data", None)

    def test_fresh_snapshot_counts_and_lists(self):
        server.STATE["data"] = _snapshot()
        r = self.c.get("/delays")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["cache-control"], "max-age=60, must-revalidate")
        t = r.text
        # T1 (6-car, counted once), T2, T3 in service with a delay; T4 out of
        # service and T5 with no delay are not counted.
        self.assertIn("<strong>3</strong> trains in service with a live time", t)
        self.assertIn("<strong>2</strong> running 2 minutes or more late", t)
        self.assertIn("<strong>1</strong> of them 5 minutes or more", t)
        self.assertIn("<strong>1</strong> rail trip cancelled today", t)
        late = t[t.index('id="late"'):t.index('id="cancelled"')]
        self.assertEqual(late.count("<tr><td>"), 2)
        self.assertLess(late.index("7 min"), late.index("2 min"))      # worst first
        canc = t[t.index('id="cancelled"'):]
        self.assertIn("07:15", canc)
        self.assertNotIn("08:00", canc)     # bus cancellation excluded
        self.assertNotIn("09:00", canc)     # another day's service excluded

    def test_stale_snapshot_claims_nothing(self):
        server.STATE["data"] = _snapshot(stale=True)
        t = self.c.get("/delays").text
        self.assertIn("could not be checked", t)
        self.assertNotIn("trains in service with a live time", t)
        self.assertNotIn("None of the trains with a live time is marked", t)
        self.assertNotIn("No rail trips are marked cancelled", t)
        server.STATE["data"] = _snapshot(age=3600)          # old but not flagged
        self.assertIn("could not be checked", self.c.get("/delays").text)

    def test_quiet_network_says_so(self):
        d = _snapshot()
        d["trains"] = [_train("T9", "E-W", 30, "AMP 9")]
        d["cancellations"] = {}
        server.STATE["data"] = d
        t = self.c.get("/delays").text
        self.assertIn("None of the trains with a live time is marked 2 minutes or more late", t)
        self.assertIn("No rail trips are marked cancelled for today", t)

    def test_no_timed_trains_and_missing_service_date(self):
        d = _snapshot()
        d["trains"] = []
        d["cancellations"]["undated"] = {"cancelled": True, "route_id": "E-W-201",
                                         "start_time": "10:45:00"}
        server.STATE["data"] = d
        t = self.c.get("/delays").text
        self.assertIn("no in-service trains have a live time", t)
        self.assertNotIn("None of the trains with a live time is marked", t)
        self.assertNotIn("10:45", t)
        self.assertIn("trips without a service date are excluded", t)
        self.assertIn("Scheduled start", t)

    def test_alerts_missing_stale_and_current(self):
        self.assertIn("could not be loaded", pages.delays_page(None, None, None, False))
        stale = pages.delays_page(None, {"stale": True, "now": [], "upcoming": []}, None, False)
        self.assertIn("could not be confirmed as current", stale)
        self.assertNotIn("No Auckland Transport service alerts", stale)
        current = pages.delays_page(None, {"now": [], "upcoming": []}, None, False)
        self.assertIn("No Auckland Transport service alerts", current)

    def test_seo_contract_and_links(self):
        server.STATE["data"] = _snapshot()
        self.assertEqual(self.c.head("/delays").status_code, 200)
        self.assertIn("https://hoki.co.nz/delays</loc>", self.c.get("/sitemap.xml").text)
        self.assertIn('href="/delays"', self.c.get("/station/newmarket").text)
        t = self.c.get("/delays").text
        self.assertIn('<link rel="canonical" href="https://hoki.co.nz/delays">', t)
        self.assertIn("not Auckland Transport&rsquo;s official punctuality figure", pages.delays_page(
            None, None, {"trips": 4, "on_time": 3, "routes": {"E-W": {"trips": 4, "on_time": 3}}}, False))


class TestTripPunctuality(unittest.TestCase):
    def test_latest_reading_per_trip_and_filters(self):
        a = archive.Archive(os.path.join(_tmp, "a.db"))
        a.open()
        db = a._db
        assert db is not None
        db.execute("INSERT INTO unit(unit_pk, unit) VALUES (1,'AMP 1'),(2,'AMP 2'),(3,'AMP 3')")
        db.execute("INSERT INTO trip(trip_pk, trip_id, route) VALUES (1,'A','E-W'),(2,'B','E-W'),(3,'C','S-C'),(4,'D','S-C')")
        since = 1_000_000
        ins = archive.F_IN_SERVICE
        rows = [
            (since + 10, 1, 1, 600, ins), (since + 20, 1, 1, 120, ins),    # A: recovered -> on time
            (since + 10, 2, 2, 60, ins), (since + 30, 2, 2, 400, ins),     # B: ended late
            (since + 10, 3, 3, 299, ins),                                  # C: just under 5 min
            (since + 40, 3, 4, 900, 0),                                    # D: out of service only
            (since - 50, 1, 4, 900, ins),                                  # before `since`
        ]
        db.executemany("INSERT INTO obs(ts, unit_pk, trip_pk, delay_s, flags) VALUES (?,?,?,?,?)", rows)
        db.commit()
        p = a.trip_punctuality(since)
        assert p is not None
        self.assertEqual(p["trips"], 3)
        self.assertEqual(p["on_time"], 2)
        self.assertEqual(p["routes"]["E-W"], {"trips": 2, "on_time": 1})
        self.assertEqual(p["routes"]["S-C"], {"trips": 1, "on_time": 1})
        html = pages.delays_page(None, None, p, False)
        self.assertIn("<strong>67%</strong> of 3 train trips", html)
        a.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
