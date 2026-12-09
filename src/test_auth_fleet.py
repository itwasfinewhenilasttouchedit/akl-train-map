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

class _IPReq:
    client = type("Peer", (), {"host": "198.51.100.10"})()
    headers = {"x-forwarded-for": "203.0.113.77", "fly-client-ip": "203.0.113.78"}
assert client_ip(_IPReq()) == "198.51.100.10"

# Behind a trusted proxy (the S21 docker gateway, where cloudflared's
# connections arrive), CF-Connecting-IP wins: Cloudflare overwrites it, while
# the first X-Forwarded-For entry is whatever the client sent.
class _CFReq:
    client = type("Peer", (), {"host": "172.18.0.1"})()
    headers = {"x-forwarded-for": "203.0.113.77, 198.51.100.200",
               "cf-connecting-ip": "198.51.100.200"}
os.environ["FLEET_TRUSTED_PROXY_CIDRS"] = "172.18.0.1/32"
assert client_ip(_CFReq()) == "198.51.100.200"
_CFReq.headers = {"x-forwarded-for": "203.0.113.77", "cf-connecting-ip": "not-an-ip"}
assert client_ip(_CFReq()) == "203.0.113.77"  # pre-existing XFF fallback
assert client_ip(_IPReq()) == "198.51.100.10"  # untrusted peer: headers ignored
os.environ.pop("FLEET_TRUSTED_PROXY_CIDRS")
assert client_ip(_CFReq()) == "172.18.0.1"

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

print("auth/ride checks passed")
