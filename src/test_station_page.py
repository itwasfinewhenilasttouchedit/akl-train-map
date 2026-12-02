#!/usr/bin/env python3
"""Station-page contracts: facts, crawlable departures and fallback behaviour."""
import os, re, sys, tempfile, unittest
os.environ["FEEDBACK_DB"] = tempfile.mktemp()
os.environ["ARCHIVE_DB"] = "off"
os.environ["ORDER_LATCH"] = tempfile.mktemp()
os.environ["TRAINS_CACHE"] = tempfile.mktemp()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fastapi.testclient import TestClient
import feedback
feedback.init_db()
import server

class TestStationPages(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)

    def test_glen_eden_facts_and_title(self):
        r = self.client.get("/station/glen-eden")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<title>Glen Eden train times", r.text)
        self.assertIn("Next departures", r.text)
        self.assertIn("Fruitvale Rd", r.text)
        self.assertIn("Sunnyvale", r.text)
        self.assertIn("Journey to Waitematā", r.text)
        self.assertRegex(r.text, r"about (3[0-9]|4[0-5]) minutes")
        self.assertNotIn("first train", r.text.lower())
        self.assertNotIn("frequency", r.text.lower())

    def test_station_copy_has_rider_line_names_and_deduped_neighbours(self):
        for slug in ('glen-eden', 'waitemata', 'newmarket', 'penrose', 'onehunga', 'pukekohe'):
            r = self.client.get('/station/' + slug)
            self.assertEqual(r.status_code, 200)
            visible = re.sub(r'<script.*?</script>', '', r.text, flags=re.S)
            self.assertNotRegex(visible, r'(?<![A-Za-z])[EOS]-[WC](?![A-Za-z])')
            neighbours = re.search(r'Neighbouring stations</h2><ul class="cols">(.*?)</ul>', visible, re.S)
            if neighbours:
                names = re.findall(r'<a class="chip"[^>]*>([^<]+)</a>', neighbours.group(1))
                self.assertEqual(len(names), len(set(names)), slug)
        glen = re.sub(r'<script.*?</script>', '', self.client.get('/station/glen-eden').text, flags=re.S)
        self.assertIn('Onehunga–West services', glen)
        self.assertNotIn('Onehunga Line', glen)

        r = self.client.get("/station/waitemata")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("Journey to Waitematā", r.text)

    def test_live_board_failure_uses_scheduled_fallback(self):
        original = server.board.movements
        server.board.movements = lambda _codes: (_ for _ in ()).throw(RuntimeError("feed down"))
        try:
            r = self.client.get("/station/glen-eden")
        finally:
            server.board.movements = original
        self.assertEqual(r.status_code, 200)
        self.assertIn("scheduled departures from the timetable", r.text)
        self.assertIn("Next departures", r.text)

if __name__ == "__main__":
    unittest.main()
