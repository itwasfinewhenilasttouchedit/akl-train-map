"""Network-free Eventfinda parser and Basic-auth tests."""
from __future__ import annotations

import asyncio
import base64
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import events  # noqa: E402

NOW = 1_700_000_000


def ef(name="Show", venue="Eden Park", url="https://eventfinda.co.nz/e/1",
       start=NOW + 3600, end=NOW + 7200):
    return {"name": name, "datetime_start": start, "datetime_end": end,
            "url": url, "venue": {"name": venue}}


class EventfindaTests(unittest.TestCase):
    def test_exact_venue_mapping_and_window(self):
        got = events.parse_eventfinda({"events": [
            ef(), ef("Arena", venue="Spark Arena", url="https://eventfinda.co.nz/e/2"),
            ef("Other", venue="Aotea Centre"),
            ef("Old", start=NOW - 7201, end=NOW - 1),
        ]}, NOW)
        self.assertEqual(["Kingsland", "Waitemata"], [r["station"] for r in got])
        self.assertEqual("https://eventfinda.co.nz/e/1", got[0]["source_url"])

    def test_malformed_and_untrusted_records_are_ignored(self):
        with self.assertRaises(ValueError):
            events.parse_eventfinda({"events": "bad"}, NOW)
        self.assertEqual([], events.parse_eventfinda(
            {"events": [ef(url="https://example.test/e/1"),
                        ef(start="bad")]}, NOW))

    def test_basic_auth_uses_exact_username_and_password(self):
        created = []
        requests = []

        class Response:
            def raise_for_status(self): pass
            def json(self): return {"events": []}

        class Client:
            def __init__(self, **kwargs): created.append(self)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def get(self, *args, **kwargs):
                requests.append((args, kwargs))
                request = httpx.Request("GET", args[0])
                auth_request = next(kwargs["auth"].auth_flow(request))
                self.authorization = auth_request.headers["Authorization"]
                return Response()

        with patch.object(events.httpx, "AsyncClient", Client):
            self.assertEqual([], asyncio.run(events.fetch_eventfinda(
                "wwwhokiconz", "runtime-test-secret", now=NOW)))
        scheme, encoded = created[0].authorization.split(" ", 1)
        self.assertEqual("Basic", scheme)
        self.assertEqual("wwwhokiconz:runtime-test-secret",
                         base64.b64decode(encoded).decode("ascii"))
        self.assertEqual(events.EVENTFINDA_URL, requests[0][0][0])
        self.assertEqual({
            "location_slug": "auckland-eden-park,spark-arena-auckland",
            "start_date": "2023-11-14",
            "end_date": "2023-11-21",
            "order": "date",
        }, requests[0][1]["params"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
