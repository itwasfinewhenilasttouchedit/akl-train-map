#!/usr/bin/env python3
"""Realistic ride matcher, history, and endpoint contract checks."""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
tmp = Path(tempfile.mkdtemp(prefix="ride-match-"))
os.environ["FEEDBACK_DB"] = str(tmp / "state.db")
os.environ["FLEET_COOKIE_SECURE"] = "0"
import auth

auth.init_db()
uid, session = auth.consume_magic_link(auth.create_magic_link("new@example.test"))
assert auth.user_for_session(session)["username"] is None
assert auth.set_username(uid, "rider") == "@rider"
try:
    auth.set_username(uid, "hokiFan")
    raise AssertionError("reserved username accepted")
except ValueError:
    pass
# Migration from the old mandatory schema remains safe and idempotent.
old = tmp / "old.db"
auth.DB_PATH = old
with sqlite3.connect(old) as c:
    c.executescript(
        "CREATE TABLE fleet_user(id INTEGER PRIMARY KEY,email TEXT NOT NULL UNIQUE,username TEXT NOT NULL,username_cf TEXT NOT NULL UNIQUE,created_at INTEGER NOT NULL,verified_at INTEGER NOT NULL);"
        "CREATE TABLE fleet_magic_link(token_hash TEXT PRIMARY KEY,email TEXT NOT NULL,username TEXT NOT NULL,expires_at INTEGER NOT NULL,used_at INTEGER);"
        "INSERT INTO fleet_user VALUES(1,'x@example.test','@Xman','@xman',1,1);"
    )
auth.init_db(); auth.init_db()
with sqlite3.connect(old) as c:
    assert c.execute("SELECT username FROM fleet_user WHERE id=1").fetchone()[0] == "@Xman"
auth.DB_PATH = tmp / "state.db"

import server

BASE = 1_700_000_000.0
server._POSITION_HISTORY.clear()
server._RIDE_TOKENS.clear()

def lat_at(ts):
    return -36.850000 + (ts - BASE) * 24.444444 / 111320.0

def feed(poll_ts, age):
    fix_ts = poll_ts - age
    server._record_position_history({
        "ts": poll_ts,
        "trains": [
            {"id": "lead", "unit": "AMP 701", "lat": lat_at(fix_ts), "lon": 174.760000,
             "speed_kmh": 88, "bearing": 0, "line": "Western",
             "dest": "Swanson", "fix_age_s": age},
            {"id": "rear", "unit": "AMP 702", "lat": lat_at(fix_ts), "lon": 174.760000,
             "speed_kmh": 88, "bearing": 0, "line": "Western",
             "dest": "Swanson", "fix_age_s": age},
            {"id": "far", "unit": "AMP 799", "lat": lat_at(fix_ts), "lon": 174.771000,
             "speed_kmh": 88, "bearing": 0, "line": "Western", "dest": "Swanson",
             "fix_age_s": age},
        ],
        "services": [
            {"lead_id": "lead", "set_nos": [701, 702],
             "units": ["AMP 701", "AMP 702"]},
            {"lead_id": "far", "set_nos": [799], "units": ["AMP 799"]},
        ],
    })

# Poll history through the production recorder; the final fix is t=30 and the
# final half of the phone track requires dead-reckoning extrapolation.
for poll, age in zip((BASE, BASE + 20, BASE + 40, BASE + 60), (8, 16, 24, 30)):
    feed(poll, age)
assert len(server._POSITION_HISTORY[701]) == 4
assert server._POSITION_HISTORY[701][0]["feed_ts"] == BASE - 8
samples = [{"timestamp": BASE + i, "lat": lat_at(BASE + i), "lon": 174.760000,
            "accuracy": 10, "speed": None, "heading": None} for i in range(0, 61, 2)]
reason, candidates = server._match(samples)
assert reason == "ok"
assert [x["set_no"] for x in candidates] == [701, 702]
assert [x["unit_label"] for x in candidates] == ["AMP 701", "AMP 702"]
assert all(x["coupled_with"] == ([702] if x["set_no"] == 701 else [701]) for x in candidates)
assert all(x["match"]["ratio"] >= .8 for x in candidates)
assert 799 not in {x["set_no"] for x in candidates}
# A full 30 seconds beyond the final feed fix proves old endpoint clamping fails.
assert samples[-1]["timestamp"] - server._POSITION_HISTORY[701][-1]["feed_ts"] == 30
assert server._interpolate(server._POSITION_HISTORY[701], BASE + 121) is None
# One GPS outlier is tolerated while still retaining the coupled, ordered result.
outlier = list(samples); outlier[10] = dict(outlier[10], lat=outlier[10]["lat"] + .0004)
assert server._match(outlier)[0] == "ok"
stationary = [dict(x, lat=-36.85, lon=174.76) for x in samples]
assert server._match(stationary)[0] == "not_moving"
assert server._match([dict(x, accuracy=100) for x in samples])[0] == "poor_accuracy"
assert server._match(samples[:6])[0] == "too_short"
gap_samples = list(samples); gap_samples[10] = dict(gap_samples[10], timestamp=gap_samples[10]["timestamp"] + 20)
assert server._match(gap_samples)[0] == "gaps"
server._POSITION_HISTORY.clear()
assert server._match(samples)[0] == "no_live_data"
for poll, age in zip((BASE, BASE + 20, BASE + 40, BASE + 60), (8, 16, 24, 30)):
    feed(poll, age)

# A coupled AM 1059/AM 443 has independent AT vehicle fixes.  A rider on the
# rear AM 443 is over 75 m + phone accuracy from the displayed front AM 1059;
# copying the lead position into both histories (the old recorder) rejects this
# real rear-set track.  The rear also has its own older fix, so both timestamp
# correction and velocity must come from AM 443 itself.
server._POSITION_HISTORY.clear()
def coupled_feed(poll_ts):
    rear_fix_ts = poll_ts - 5
    server._record_position_history({
        "ts": poll_ts,
        "trains": [
            {"id": "front", "unit": "AM 1059", "lat": lat_at(poll_ts),
             "lon": 174.758000, "speed_kmh": 88, "bearing": 0,
             "line": "Southern", "dest": "Manukau", "fix_age_s": 0},
            {"id": "rear", "unit": "AM 443", "lat": lat_at(rear_fix_ts),
             "lon": 174.760000, "speed_kmh": 88, "bearing": 0,
             "line": "Southern", "dest": "Manukau", "fix_age_s": 5},
        ],
        "services": [{"lead_id": "front", "set_nos": [1059, 443],
                      "units": ["AM 1059", "AM 443"]}],
    })

for poll in (BASE, BASE + 20, BASE + 40, BASE + 60):
    coupled_feed(poll)
rear_samples = [{"timestamp": BASE + i, "lat": lat_at(BASE + i), "lon": 174.760000,
                 "accuracy": 10, "speed": None, "heading": None}
                for i in range(0, 61, 2)]
assert server._POSITION_HISTORY[1059][-1]["lon"] == 174.758000
assert server._POSITION_HISTORY[443][-1]["lon"] == 174.760000
assert server._POSITION_HISTORY[1059][-1]["feed_ts"] == BASE + 60
assert server._POSITION_HISTORY[443][-1]["feed_ts"] == BASE + 55
reason, rear_candidates = server._match(rear_samples, restricted=443)
assert reason == "ok"
assert [x["set_no"] for x in rear_candidates] == [443]
assert rear_candidates[0]["unit_label"] == "AM 443"
assert rear_candidates[0]["coupled_with"] == [1059]
assert server._match(rear_samples, restricted=1059)[0] == "no_train_nearby"
# A missing rear fix is never replaced by the front fix.
server._record_position_history({"ts": BASE + 80, "trains": [
    {"id": "front", "unit": "AM 1059", "lat": lat_at(BASE + 80), "lon": 174.758,
     "speed_kmh": 88, "bearing": 0, "fix_age_s": 0}],
    "services": [{"lead_id": "front", "set_nos": [1059, 443],
                  "units": ["AM 1059", "AM 443"]}]})
assert server._POSITION_HISTORY[443][-1]["feed_ts"] == BASE + 55

# Restore the general fixture for endpoint contract tests.
server._POSITION_HISTORY.clear()
for poll, age in zip((BASE, BASE + 20, BASE + 40, BASE + 60), (8, 16, 24, 30)):
    feed(poll, age)

class FakeRequest:
    def __init__(self, body, session_cookie):
        self.body = body
        self.cookies = {"fleet_session": session_cookie}
    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body

def payload(response):
    return json.loads(response.body)

async def endpoint_checks():
    verify = await server.api_ride_verify(FakeRequest({"samples": samples, "final": False}, session))
    assert verify.status_code == 200
    token = payload(verify)["token"]
    denied = await server.api_ride_confirm(FakeRequest({"token": token, "set_no": 799}, session))
    assert denied.status_code == 400 and payload(denied)["reason"] == "set_not_allowed"
    verify = await server.api_ride_verify(FakeRequest({"samples": samples}, session))
    token = payload(verify)["token"]
    confirmed = await server.api_ride_confirm(FakeRequest({"token": token, "set_no": 701}, session))
    assert confirmed.status_code == 200 and payload(confirmed)["ok"] is True
    replay = await server.api_ride_confirm(FakeRequest({"token": token, "set_no": 701}, session))
    assert replay.status_code == 400 and payload(replay)["reason"] == "invalid_token"
    other_uid, other_session = auth.consume_magic_link(auth.create_magic_link("other@example.test"))
    verify = await server.api_ride_verify(FakeRequest({"samples": samples}, session))
    other = await server.api_ride_confirm(FakeRequest({"token": payload(verify)["token"], "set_no": 701}, other_session))
    assert other.status_code == 400 and payload(other)["reason"] == "invalid_token"
    malformed = await server.api_ride_confirm(FakeRequest(json.JSONDecodeError("bad", "", 0), session))
    assert malformed.status_code == 400 and payload(malformed)["reason"] == "invalid_token"
    # 2026-12-08: an unmatched probe asks for more with the probe copy; the
    # same track submitted final is a real rejection.
    far = [dict(x, lon=174.80) for x in samples]
    probe = await server.api_ride_verify(FakeRequest({"samples": far, "final": False}, session))
    assert probe.status_code == 200 and payload(probe)["reason"] == "need_more"
    assert payload(probe)["message"] == "Matching to live train data — can take up to a minute. Keep this screen open."
    final = await server.api_ride_verify(FakeRequest({"samples": far, "final": True}, session))
    assert final.status_code == 400 and payload(final)["reason"] == "no_train_nearby"

asyncio.run(endpoint_checks())

# 2026-12-08: a speed-0 platform fix followed by a departing phone. The newest
# fix is stationary (AT reports bearing 0 then) and 30 s behind the phone; the
# set must still match from its own earlier moving fixes' heading.
server._POSITION_HISTORY.clear()
def platform_feed(poll_ts, fix_ts, lat, speed):
    server._record_position_history({"ts": poll_ts, "trains": [
        {"id": "p", "unit": "AMP 777", "lat": lat, "lon": 174.76, "speed_kmh": speed,
         "bearing": 0 if speed == 0 else 180, "fix_age_s": poll_ts - fix_ts}],
        "services": [{"lead_id": "p", "set_nos": [777], "units": ["AMP 777"]}]})
platform_feed(BASE, BASE - 40, -36.8480, 40)          # arriving southbound
platform_feed(BASE + 20, BASE - 20, -36.8500, 0)      # stopped at the platform
dep = [{"timestamp": BASE - 10 + i, "lat": -36.8500 - 0.5 * 0.9 * i * i / 111320.0, "lon": 174.76,
        "accuracy": 10, "speed": None, "heading": None} for i in range(0, 41)]
# Newest fix is at BASE-20 and the phone runs BASE-10..BASE+30: lead 50 s.
reason, cands = server._match(dep)
assert reason == "ok" and [c["set_no"] for c in cands] == [777], (reason, cands)
assert cands[0]["match"]["basis"] == "anchor"
# The same departure heading NORTH (wrong way) is not anchored.
wrong = [dict(s, lat=-36.8500 + (-36.8500 - s["lat"])) for s in dep]
assert server._match(wrong)[0] != "ok"
# Speed floor: 20 s from a speed-0 fix gives slack, never zero.
assert server._slack_m({"_extrapolated_s": 20.0, "_speed_mps": 0.0}) == 0.15 * 20 * 15
assert server._slack_m({"_extrapolated_s": 5.0, "_speed_mps": 0.0}) == 0.0
assert server._slack_m({"_extrapolated_s": 90.0, "_speed_mps": 60.0}) == 500.0
print("ride matcher checks passed: 37")
