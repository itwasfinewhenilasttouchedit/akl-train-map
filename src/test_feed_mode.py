"""Network-free feed-mode integration checks."""
from __future__ import annotations
import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alerts
import board
import consist_at
import feed_client
import live

PASS = FAIL = 0

def check(name, condition):
    global PASS, FAIL
    if condition:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)

os.environ["AKL_FEED_URL"] = "http://fake-feed"
os.environ["AKL_FEED_TOKEN"] = "not-a-real-secret"
feed_client.clear_cache()
now = time.time()
tid = "TEST-TRIP"
old_trips, old_stops = live.TRIPS, live.STOPS
live.TRIPS = {tid: {"route": "S-C", "head": "Test", "calls": [["A", 0], ["B", 120]]}}
live.STOPS = {"A": {"name": "Alpha 1", "lat": -36.9, "lon": 174.8},
              "B": {"name": "Beta 1", "lat": -36.91, "lon": 174.81}}
vehicle = {"vehicle": {"vehicle": {"label": "AMP 123", "id": "v1"},
                         "trip": {"trip_id": tid, "route_id": "S-C-201"},
                         "position": {"latitude": -36.905, "longitude": 174.805,
                                      "bearing": 90, "speed": 10},
                         "timestamp": now}}
responses = {
    "vehicles": ({"vehicles": [vehicle]}, 1, False),
    "tripupdates": ({"trips": {tid: {"code": "A", "t": now,
                                      "delay": 45, "seq": 1, "unit": "AMP 123",
                                      "route_id": "S-C-201"}},
                      "cancelled": {tid: {"cancelled": True, "skipped": [],
                                                   "route_id": "S-C-201"}}}, 2, False),
}
async def fake_get(path):
    return responses[path]
feed_client.get = fake_get
async def no_at(*args, **kwargs):
    raise AssertionError("AT fetch attempted in feed mode")
live.fetch_both = no_at
result = asyncio.run(live.collect())
check("vehicles and updates produce train", result["count"] == 1)
check("delay reaches existing train shape", result["trains"][0]["delay_s"] == 45)
check("cancellation reaches output", result["cancellations"][tid]["cancelled"] is True)
check("feed age is exposed", result["feed_age_s"] == 2)

# Departure and consist adapters use only the feed endpoint in feed mode.
def fake_sync(path):
    if path.startswith("departures/"):
        return ({"movements": [{"expectedDepartureTime": "2099-01-01T00:00:00Z",
                                  "scheduledDepartureTime": "2099-01-01T00:00:00Z",
                                  "destinationDisplay": "Beta", "monitored": True}]}, 1, False)
    return ({"response": ["AMP        123", "AMP        456"]}, 1, False)
feed_client.get_sync = fake_sync
movements = board._fetch("100")
check("departures board feed adapter", movements[0]["destinationDisplay"] == "Beta")
units = consist_at._fetch(tid)
check("consist feed adapter", len(units) == 2)

async def fake_alert_get(path):
    return ({"now": [{"id": "a1", "header": "Delay"}], "upcoming": [],
             "total_feed": 1}, 4, False)
feed_client.get = fake_alert_get
alert_data = asyncio.run(alerts.fetch("", set(), set()))
check("alerts feed adapter", alert_data["now"][0]["id"] == "a1")
check("alerts age is exposed", alert_data["feed_age_s"] == 4)

# A cached/stale response is still returned rather than invoking AT or raising.
async def stale_get(path):
    return (responses.get(path, ({}, 999, True))[0], 999, True)
feed_client.get = stale_get
stale = asyncio.run(live.collect())
check("feed down/stale is marked", stale["stale"] is True and stale["feed_age_s"] == 999)

live.TRIPS, live.STOPS = old_trips, old_stops
print(f"{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
