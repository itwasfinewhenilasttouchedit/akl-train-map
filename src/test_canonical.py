#!/usr/bin/env python3
"""Host and scheme canonicalisation tests."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp(prefix="test_canonical_")
os.environ["FEEDBACK_DB"] = os.path.join(_TMP, "feedback.db")
os.environ["ARCHIVE_DB"] = "off"
os.environ["ORDER_LATCH"] = os.path.join(_TMP, "order_latch.json")
os.environ["TRAINS_CACHE"] = os.path.join(_TMP, "last_trains.json")
from fastapi.testclient import TestClient  # noqa: E402
import feedback  # noqa: E402
feedback.init_db()
import server  # noqa: E402


class TestCanonicalRedirect(unittest.TestCase):
    def setUp(self):
        self.c = TestClient(server.app, follow_redirects=False)

    def test_trains_host_redirects_path_and_query(self):
        r = self.c.get("/station/waitemata?x=1", headers={"host": "trains.hoki.co.nz"})
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r.headers["location"], "https://hoki.co.nz/station/waitemata?x=1")

    def test_plain_http_forwarded_redirects(self):
        r = self.c.get("/", headers={"host": "hoki.co.nz", "x-forwarded-proto": "http"})
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r.headers["location"], "https://hoki.co.nz/")

    def test_trains_host_api_is_exempt(self):
        r = self.c.get("/api/health", headers={"host": "trains.hoki.co.nz"})
        self.assertEqual(r.status_code, 200)

    def test_http_api_is_exempt(self):
        r = self.c.get("/api/trains", headers={"host": "hoki.co.nz", "x-forwarded-proto": "http"})
        self.assertNotEqual(r.status_code, 301)

    def test_cf_visitor_http_redirects(self):
        r = self.c.get("/sitemap.xml", headers={"host": "hoki.co.nz", "cf-visitor": '{"scheme":"http"}'})
        self.assertEqual(r.status_code, 301)
        self.assertEqual(r.headers["location"], "https://hoki.co.nz/sitemap.xml")

    def test_absent_scheme_header_does_not_redirect(self):
        r = self.c.get("/", headers={"host": "hoki.co.nz"})
        self.assertEqual(r.status_code, 200)

    def test_https_forwarded_does_not_redirect(self):
        r = self.c.get("/", headers={"host": "hoki.co.nz", "x-forwarded-proto": "https"})
        self.assertEqual(r.status_code, 200)

    def test_other_hosts_and_localhost_are_noop(self):
        for host in ("127.0.0.1", "localhost", "example.test"):
            r = self.c.get("/", headers={"host": host, "x-forwarded-proto": "http"})
            self.assertEqual(r.status_code, 200, host)


if __name__ == "__main__":
    unittest.main(verbosity=2)
