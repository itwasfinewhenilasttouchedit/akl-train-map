#!/usr/bin/env python3
"""Focused account, privacy, and GPS-boundary checks.

Run: python src/test_auth_fleet.py
"""
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
tmp = Path(tempfile.mkdtemp(prefix="fleet-auth-"))
os.environ["FEEDBACK_DB"] = str(tmp / "state.db")
os.environ["FLEET_OWNER_EMAIL"] = "owner@example.test"
os.environ["FLEET_COOKIE_SECURE"] = "0"
import auth

auth.init_db()
assert auth.canonical_username("rider") == "@rider"
assert auth.canonical_username("@Rider") == "@Rider"
for bad in ("hokiFan", "@thehoki2"):
    try:
        auth.canonical_username(bad)
        raise AssertionError("reserved username accepted")
    except ValueError:
        pass
assert auth.validate_account("owner@example.test", "TheHoki")[1] == "@TheHoki"
try:
    auth.validate_account("other@example.test", "@TheHoki")
    raise AssertionError("owner reservation bypassed")
except ValueError:
    pass

raw = auth.create_magic_link("rider@example.test", "Rider")
assert len(raw) >= 32
uid, session = auth.consume_magic_link(raw)
assert session
assert auth.consume_magic_link(raw) is None, "magic link was replayable"
new_uid, new_session = auth.consume_magic_link(auth.create_magic_link("email-only@example.test"))
assert auth.user_for_session(new_session)["username"] is None
assert auth.set_username(new_uid, "EmailOnly") == "@EmailOnly"

uid2, _ = auth.consume_magic_link(auth.create_magic_link("other@example.test", "Other"))
assert auth.record_ride(uid2, 701, 100, 131, 5, 20, 10) is True
assert auth.record_ride(uid2, 701, 100, 131, 5, 20, 10) is False
assert auth.ridden_for_user(uid2) == {701}

# Geometry thresholds used by the server: wrap-around bearings are close.
import server
from server import _bearing_diff, _movement_matches, _finite_gps_values, client_ip
assert _bearing_diff(359, 1) == 2
assert _bearing_diff(25, 0) == 25
assert _bearing_diff(26, 0) == 26
sample = [(0, 0, 0, 5, 10.0, 90.0)]
assert _movement_matches(sample, 36.0, 90.0) is True
assert _movement_matches(sample, 36.0, 115.0) is True
assert _movement_matches(sample, 36.0, 115.1) is False
assert _movement_matches(sample, 36.0, None) is False
assert _movement_matches(sample, 7.1, 90.0) is False
assert _movement_matches([(0, 0, 0, 5, 2.0, 90.0)], 36.0, 90.0) is False
assert _finite_gps_values(1, 2, 3, 4, 5, 6) is True
for bad in (float("nan"), float("inf"), float("-inf")):
    assert _finite_gps_values(1, 2, 3, 4, 5, bad) is False
assert auth.allow_rate("test-bucket", 2, 3600, now=100) is True
assert auth.allow_rate("test-bucket", 2, 3600, now=101) is True
assert auth.allow_rate("test-bucket", 2, 3600, now=102) is False

# Mixed windows share one table. An hourly check hours later must NOT prune a
# still-current daily bucket (the old code pruned by the caller's window).
DAY0 = 86400 * 1000
assert auth.allow_rate("mix-daily", 2, 86400, now=DAY0 + 10) is True
assert auth.allow_rate("mix-daily", 2, 86400, now=DAY0 + 20) is True
for h in range(1, 23):  # hourly traffic all day long
    auth.allow_rate("mix-hourly", 100, 3600, now=DAY0 + h * 3600)
assert auth.allow_rate("mix-daily", 2, 86400, now=DAY0 + 23 * 3600) is False, \
    "daily cap reset by an hourly prune"
assert auth.allow_rate("mix-daily", 2, 86400, now=DAY0 + 86400 + 5) is True  # next day
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    _rows = dict(_db.execute("SELECT bucket, MAX(expires_at) FROM fleet_rate_limit "
                             "WHERE bucket LIKE 'mix-%' GROUP BY bucket").fetchall())
assert _rows["mix-daily"] == DAY0 + 2 * 86400, _rows
# Expired rows go at zero traffic too, via the scheduled purge.
assert auth.purge_rate_limits(now=DAY0 + 3 * 86400) >= 1
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    assert _db.execute("SELECT COUNT(*) FROM fleet_rate_limit WHERE bucket LIKE 'mix-%'").fetchone()[0] == 0
# Legacy rows (pre-migration, no expiry) are kept for the longest window.
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    _db.execute("INSERT INTO fleet_rate_limit(bucket,window_start,hits) VALUES('legacy',?,1)", (DAY0,))
auth.purge_rate_limits(now=DAY0 + 86400 - 1)
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    assert _db.execute("SELECT COUNT(*) FROM fleet_rate_limit WHERE bucket='legacy'").fetchone()[0] == 1
auth.purge_rate_limits(now=DAY0 + 86400 + 1)
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    assert _db.execute("SELECT COUNT(*) FROM fleet_rate_limit WHERE bucket='legacy'").fetchone()[0] == 0
# Migration: an old table without expires_at gains it, rows intact.
_old = tmp / "old.db"
with sqlite3.connect(_old) as _db:
    _db.execute("CREATE TABLE fleet_rate_limit(bucket TEXT NOT NULL, window_start INTEGER NOT NULL, "
                "hits INTEGER NOT NULL, PRIMARY KEY(bucket, window_start))")
    _db.execute("INSERT INTO fleet_rate_limit VALUES('old',0,3)")
_saved_db = auth.DB_PATH
auth.DB_PATH = _old
auth.init_db()
assert auth.allow_rate("old2", 1, 3600, now=100) is True
auth.DB_PATH = _saved_db
with sqlite3.connect(_old) as _db:
    assert "expires_at" in {r[1] for r in _db.execute("PRAGMA table_info(fleet_rate_limit)")}

class _IPReq:
    client = type("Peer", (), {"host": "198.51.100.10"})()
    headers = {"x-forwarded-for": "203.0.113.77", "fly-client-ip": "203.0.113.78",
               "cf-connecting-ip": "203.0.113.79"}
assert client_ip(_IPReq()) == "198.51.100.10"

# Proxy identity fails closed. Forwarded identity needs BOTH the trusted peer
# CIDR and the ONE authoritative header; there is no Fly/XFF fallback.
class _CFReq:
    client = type("Peer", (), {"host": "172.18.0.1"})()
    headers = {"x-forwarded-for": "203.0.113.77, 198.51.100.200",
               "cf-connecting-ip": "198.51.100.200"}
os.environ["FLEET_TRUSTED_PROXY_CIDRS"] = "172.18.0.1/32"
os.environ.pop("FLEET_CLIENT_IP_HEADER", None)
assert client_ip(_CFReq()) == "172.18.0.1"  # CIDR alone trusts nothing
os.environ["FLEET_CLIENT_IP_HEADER"] = "CF-Connecting-IP"
assert client_ip(_CFReq()) == "198.51.100.200"
from server import UNATTRIBUTED_CLIENT
for hdrs in ({"x-forwarded-for": "203.0.113.77", "cf-connecting-ip": "not-an-ip"},
             {"x-forwarded-for": "203.0.113.77", "fly-client-ip": "203.0.113.78"},
             {"cf-connecting-ip": ""}, {}):
    _CFReq.headers = hdrs
    assert client_ip(_CFReq()) == UNATTRIBUTED_CLIENT, hdrs  # no XFF/Fly fallback


class _Multi:  # a repeated authoritative header is ambiguous: unattributed
    def get(self, k, d=None):
        return self.getlist(k)[0] if self.getlist(k) else d

    def getlist(self, k):
        return ["198.51.100.1", "198.51.100.2"] if k == "cf-connecting-ip" else []


_CFReq.headers = _Multi()
assert client_ip(_CFReq()) == UNATTRIBUTED_CLIENT
assert client_ip(_IPReq()) == "198.51.100.10"  # untrusted peer: headers ignored
os.environ.pop("FLEET_TRUSTED_PROXY_CIDRS")
assert client_ip(_CFReq()) == "172.18.0.1"
os.environ.pop("FLEET_CLIENT_IP_HEADER")

# Magic-link delivery failures: same generic 200, but a log line naming only
# the failure class. ssl.SSLCertVerificationError is ALSO a ValueError, which
# the old handler swallowed as "invalid address" with no log at all.
import io
import logging
import smtplib
import ssl
from fastapi.testclient import TestClient
_logbuf = io.StringIO()
_lh = logging.StreamHandler(_logbuf)
logging.getLogger("akl").addHandler(_lh)
logging.getLogger().addHandler(_lh)
_tc = TestClient(server.app)
_real_send = auth.send_magic_link
assert issubclass(ssl.SSLCertVerificationError, ValueError)
for i, (exc, label) in enumerate((
        (ssl.SSLCertVerificationError(1, "certificate verify failed: rider%d@example.test" % 0),
         "tls-certificate-verification"),
        (smtplib.SMTPRecipientsRefused({"rider1@example.test": (550, b"no")}), "smtp-recipient-refused"),
        (ConnectionRefusedError(111, "refused"), "network"))):
    def _boom(email, raw, base, _exc=exc):
        raise _exc
    auth.send_magic_link = _boom
    _r = _tc.post("/api/auth/request", json={"email": "rider%d@example.test" % i})
    assert _r.status_code == 200 and _r.json()["ok"] is True, _r.text
    assert "magic-link delivery failed: " + label in _logbuf.getvalue(), _logbuf.getvalue()
auth.send_magic_link = _real_send
_logged = _logbuf.getvalue()
for _secret in ("rider0@example.test", "rider1@example.test", "rider2@example.test", "auth-token"):
    assert _secret not in _logged, "recipient/token leaked into logs"
assert "Traceback" not in _logged
# Malformed input is still the generic answer, and is not a delivery failure.
_before = _logbuf.getvalue().count("delivery failed")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as _db:
    _db.execute("DELETE FROM fleet_rate_limit WHERE bucket LIKE 'auth-ip:%'")
for _bad in ({"email": "nope"}, ["x"], "str"):
    _r = _tc.post("/api/auth/request", json=_bad)
    assert _r.status_code == 200 and _r.json()["ok"] is True
assert _logbuf.getvalue().count("delivery failed") == _before

import asyncio
class _Req:
    cookies = {"fleet_session": session}
leader = asyncio.run(server.api_fleet_leaderboard(_Req(), 1))
leader_data = leader.body.decode()
assert '"entries":[{"rank":1,"username":"@Other","count":1,"owner":false}]' in leader_data, leader_data
assert '"me":{"rank":3,"username":"@Rider","count":0,"owner":false}' in leader_data, leader_data
assert "email" not in leader_data.lower() and "accuracy" not in leader_data.lower()
me = asyncio.run(server.api_auth_me(_Req())).body.decode()
assert '"owner":false' in me, me

# Raw coordinate fields never enter the ride table.
with sqlite3.connect(tmp / "state.db") as c:
    cols = {r[1] for r in c.execute("PRAGMA table_info(fleet_ride)")}
    assert not ({"lat", "lon", "heading", "speed", "accuracy"} & cols)
    assert c.execute("SELECT COUNT(*) FROM fleet_ride").fetchone()[0] == 1

# The agent departure board never reads rider reports: feedback.summary is not
# called and no risk object leaves it; only AT's unit assignment is attached.
import json as _json
_calls = []
_real_summary, _real_mv = server.feedback.summary, server.board.movements
server.feedback.summary = lambda *a, **k: _calls.append(1) or {}
_station = server.journey.stations()[0]["name"]
_real_tt = server.journey.departures_at
# Synthetic timetable rows: the real ones depend on the time of day CI runs.
server.journey.departures_at = lambda st, when, limit: [
    {"dep": "08:00", "dep_s": 28800, "dest": "Somewhere", "trip_id": "TT-1", "live": False}]
_tt = server.journey.departures_at(_station, None, 3)
server.STATE["data"] = {"trains": [], "assignments": {_tt[0]["trip_id"]: "AMP 321"}}
for _mv in (lambda codes: ([], "offline"),):
    server.board.movements = _mv
    _code, _body = asyncio.run(server._agent_departures(_station, 3))
    assert _code == 200 and _body["departures"], _body
    assert not _calls, "agent board read rider reports"
    assert "risk" not in _json.dumps(_body), _body
    assert _body["departures"][0].get("unit") == "AMP 321", _body["departures"][0]
_pub = _json.loads(server._departure_board(_station, 3, rider_risk=True).body)
assert _calls and "risk" in _pub["departures"][0], "public board keeps rider risk"
server.feedback.summary, server.board.movements = _real_summary, _real_mv
server.journey.departures_at = _real_tt
server.STATE["data"] = None

print("auth/ride checks passed")
