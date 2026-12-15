#!/usr/bin/env python3
"""Agent onboarding, keys, read-only API and MCP: unit + negative cases.

No network, no SMTP: the server context is faked and mail goes to a list.
The real-server, real-SMTP-socket run is src/test_agent_e2e.py.
"""
import io
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
TMP = Path(tempfile.mkdtemp(prefix="agent-access-"))
os.environ["FEEDBACK_DB"] = str(TMP / "state.db")
os.environ.pop("AGENT_ACCESS", None)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import agent_access as aa  # noqa: E402
import agent_api  # noqa: E402
import auth  # noqa: E402

auth.init_db()

LOGBUF = io.StringIO()
_h = logging.StreamHandler(LOGBUF)
_h.setLevel(logging.DEBUG)
logging.getLogger().addHandler(_h)
logging.getLogger().setLevel(logging.DEBUG)

OUTBOX: list[tuple[str, str, str]] = []
SEND_FAIL = {"on": False}
SMTP_OK = {"on": True}
FALLBACK_RAW: list[dict] = []
STATE = {"data": {
    "ts": int(time.time()) - 12, "generated": "2026-12-10T00:00:00+00:00", "source": "gtfs-realtime",
    "feed_age_s": 9, "stale": False,
    "trains": [{"trip_id": "T1", "unit": "AMP 123", "route": "WEST", "line": "Western",
                "dest": "Swanson", "eta_s": 120, "predicted": True, "lat": -36.8, "lon": 174.7,
                "risk": {"score": 0.9}, "reports": ["rider said x"], "reporter_email": "r@x.test"}],
    "ferries": [{"trip_id": "F1", "vessel": "Kea", "route": "DEV", "dest": "Devonport",
                 "eta_live": False, "lat": -36.84, "lon": 174.78, "secret": "nope"}]}}


async def fake_departures(station, limit):
    if station == "Nowhere":
        return 404, {"error": "unknown station"}
    if station == "Offline":
        return 200, {"station": station, "source": "timetable", "live_error": "timeout",
                     "departures": [{"dep": "07:00", "dest": "Britomart", "live": False}]}
    if station == "OfflineFlagged":
        return 200, {"station": station, "source": "timetable", "live_error": "timeout",
                     "departures": [{"dep": "07:00", "dest": "Britomart", "live": True,
                                     "scheduled": "06:58"},
                                    {"dep": "07:10", "dest": "Swanson"}]}
    if station == "Fallback":
        # The REAL timetable-fallback builder (journey.departures_at, what
        # server._agent_departures serves when AT's board is unavailable) run on
        # a SYNTHETIC three-trip timetable at a fixed midday clock, so the agent
        # shaping sees exactly the row shape production fallback emits
        # (dep/dep_s/mins_away/dest/platform/trip_id..., no "scheduled").
        import datetime as dt
        import journey
        saved = journey._G
        journey._G = {"routes": {}, "stops": {
            "FB1": {"name": "Fallbackville 1"}, "FB2": {"name": "Fallbackville 2"},
            "END": {"name": "Terminus 1"}, "BGN": {"name": "Origin 1"}},
            "trips": {
                "FT1": {"route": "WEST", "dir": 0, "calls": [["FB1", 43200 + 600], ["END", 43200 + 1800]]},
                "FT2": {"route": "EAST", "dir": 1,
                        "calls": [["BGN", 43200], ["FB2", 43200 + 1500], ["END", 43200 + 2400]]},
                "FT3": {"route": "WEST", "dir": 0, "calls": [["BGN", 43200], ["FB1", 43200 + 900]]}}}
        try:
            deps = journey.departures_at("Fallbackville", dt.datetime(2026, 12, 10, 12, 0), limit)
        finally:
            journey._G = saved
        FALLBACK_RAW[:] = [dict(d) for d in deps]
        return 200, {"station": station, "source": "timetable", "live_error": "offline fixture",
                     "departures": deps}
    if station == "Synthetic":
        # SYNTHETIC movements built to exercise each labelling case of the
        # real board.to_departures; not data observed from AT's feed.
        import datetime as dt
        import board
        now = dt.datetime.now(dt.timezone.utc)

        def at(minutes):
            return (now + dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        mv = [{"destinationDisplay": "Tracked", "monitored": True,
               "scheduledDepartureTime": at(10), "expectedDepartureTime": at(14)},
              {"destinationDisplay": "Untracked", "monitored": False,
               "scheduledDepartureTime": at(20), "expectedDepartureTime": at(26)},
              {"destinationDisplay": "NoExpected", "monitored": True,
               "scheduledDepartureTime": at(30)},
              {"destinationDisplay": "ExpectedOnly", "monitored": False,
               "expectedDepartureTime": at(40)}]
        return 200, {"station": station, "source": "at-live",
                     "departures": board.to_departures(mv, [], {}, limit)}
    # The server's agent board is risk-free and carries "unit" itself; a stray
    # "risk" object here must still never reach an agent.
    return 200, {"station": station, "source": "at-live", "departures": [
        {"dep": "07:42", "mins_away": 3, "dest": "Swanson", "live": True, "platform": "2",
         "unit": "AMP 123", "risk": {"unit": "AMP 999", "score": 0.7, "reports": 4}}][:limit]}


async def fake_ferry_departures(terminal, limit):
    return 200, {"terminal": terminal, "departures": [
        {"dep": "08:00", "dest": "Devonport", "live": True, "route": "DEV"}]}


async def fake_alerts():
    return {"now": [{"header": "Buses replace trains"}], "upcoming": [], "generated": int(time.time()),
            "internal": "x"}


ctx = agent_api.Context(
    state=lambda: STATE, departures=fake_departures, ferry_departures=fake_ferry_departures,
    stations=lambda: [{"name": "Newmarket", "lat": -36.87, "lon": 174.78, "stop_ids": ["x"]}],
    ferry_terminals=lambda: [{"name": "Devonport", "code": "DEV", "lat": -36.83, "lon": 174.79}],
    alerts=fake_alerts,
    client_ip=lambda r: r.headers.get("x-test-ip", "192.0.2.1"),
    bucket=lambda ip: "b-" + ip,
    admin_ok=lambda r: r.headers.get("x-admin-token") == "adm",
    revision="abc123",
    send_email=lambda to, subj, body: (_ for _ in ()).throw(RuntimeError("smtp down"))
    if SEND_FAIL["on"] else OUTBOX.append((to, subj, body)),
    smtp_configured=lambda: SMTP_OK["on"],
)
app = FastAPI()
agent_api.register(app, ctx)
c = TestClient(app)
n_ok = 0


def check(cond, msg):
    global n_ok
    assert cond, msg
    n_ok += 1


def ip(n):
    return {"x-test-ip": "198.51.100.%d" % n}


def code_from(body):
    m = re.search(r"\b(\d{8})\b", body)
    assert m, "no code in mail"
    return m.group(1)


def onboard(name, email, h=None):
    return c.post("/api/agent/onboard", json={"agent_name": name, "email": email}, headers=h or ip(1))


def bearer(k):
    return {"Authorization": "Bearer " + k}


# ---- off by default ---------------------------------------------------------
check(agent_api.enabled() is False, "agent access must default OFF")
for method, path in (("post", "/api/agent/onboard"), ("post", "/api/agent/verify"),
                     ("get", "/api/agent/v1/status"), ("post", "/api/agent/mcp"),
                     ("post", "/api/agent/v1/key/rotate")):
    r = (c.get(path) if method == "get" else c.post(path, json={}))
    check(r.status_code == 503 and "switched off" in r.text, f"{path} open while off")
for val in ("", "1", "true", "yes", "ON "):
    os.environ["AGENT_ACCESS"] = val
    check(agent_api.enabled() is (val.strip().lower() == "on"), f"AGENT_ACCESS={val!r}")
r = c.get("/llms.txt")
check(r.status_code == 200 and "Bearer" in r.text and "data_kind" in r.text, "llms.txt")
os.environ["AGENT_ACCESS"] = "on"

# ---- onboarding input / transport -------------------------------------------
for bad in ({"agent_name": "x", "email": "a@b.test"}, {"agent_name": "evil.com/x", "email": "a@b.test"},
            {"agent_name": "ok name", "email": "not-an-email"}, {"agent_name": "A" * 41, "email": "a@b.test"}):
    r = c.post("/api/agent/onboard", json=bad, headers=ip(2))
    check(r.status_code == 400, f"malformed accepted: {bad}")
r = c.post("/api/agent/onboard", content=b"x" * 9000, headers={**ip(2), "content-type": "application/json"})
check(r.status_code == 400, "oversized body")
# Invalid Unicode in onboarding/verify bodies (review t_d54e5689): a controlled
# 400 before the address is hashed, stored or mailed; never a 500.
SMTP_OK["on"] = True
_mails_before = len(OUTBOX)
for n_ip, raw in enumerate((b'{"agent_name":"Ok Bot","email":"a\\ud800@b.test"}',
                            b'{"agent_name":"Ok\\udfffBot","email":"a@b.test"}',
                            b'{"agent_name":"Ok Bot","email":"a\xed\xa0\x80@b.test"}',
                            b'{"agent_name":"Ok Bot","email":"a@b.test","\\ud800":1}')):
    r = c.post("/api/agent/onboard", content=raw, headers={**ip(60 + n_ip), "content-type": "application/json"})
    check(r.status_code == 400 and "error" in r.json(), f"onboard invalid Unicode: {raw!r}")
for raw in (b'{"email":"a\\ud800@b.test","code":"12345678"}', b'{"email":"a@b.test","code":"1\\ud8002"}'):
    r = c.post("/api/agent/verify", content=raw, headers={**ip(64), "content-type": "application/json"})
    check(r.status_code == 400 and r.json()["reason"] == "invalid_or_expired", f"verify invalid Unicode: {raw!r}")
check(len(OUTBOX) == _mails_before, "no mail for invalid-Unicode onboarding")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    check(db.execute("SELECT COUNT(*) FROM agent_pending WHERE email LIKE 'a%@b.test'").fetchone()[0] == 0,
          "nothing stored for invalid-Unicode onboarding")
SMTP_OK["on"] = False
r = onboard("Trip Helper", "op@example.test", ip(3))
check(r.status_code == 503 and not OUTBOX, "no SMTP must be an honest 503, no fake code")
SMTP_OK["on"] = True

r = onboard("Trip Helper", "Op@Example.test", ip(3))
check(r.status_code == 202 and r.json()["ok"] is True, "onboard 202")
check(len(OUTBOX) == 1 and OUTBOX[0][0] == "op@example.test", "one mail to canonical address")
code1 = code_from(OUTBOX[0][2])
check(code1 not in r.text and code1 not in OUTBOX[0][1], "code only in mail body")
uniform = r.json()
r2 = onboard("Trip Helper", "never-seen@example.test", ip(3))
check(r2.status_code == 202 and r2.json() == uniform, "uniform response for any address")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    dump = "\n".join(db.iterdump())
check(code1 not in dump, "code stored in clear")

# send failure: same answer, nothing redeemable
SEND_FAIL["on"] = True
r = onboard("Fail Bot", "fail@example.test", ip(3))
SEND_FAIL["on"] = False
check(r.status_code == 202 and r.json() == uniform, "send failure must look the same")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    check(db.execute("SELECT COUNT(*) FROM agent_pending WHERE email='fail@example.test'").fetchone()[0] == 0,
          "undelivered code must be dropped")

# A failed send cancels only ITS challenge. Overlapping requests: the newer
# code is delivered while the older send fails afterwards; the newer one must
# survive the older one's cleanup.
OUTBOX.clear()
email_c, _n, _code_old, challenge_old = aa.start("Race Bot", "race@example.test")
email_c, _n, code_new, challenge_new = aa.start("Race Bot", "race@example.test")
check(challenge_old != challenge_new, "challenges are distinct")
check(aa.cancel_pending(email_c, challenge_old) is False, "stale cleanup must not match")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    check(db.execute("SELECT COUNT(*) FROM agent_pending WHERE email='race@example.test'").fetchone()[0] == 1,
          "newer challenge survives an older failed send")
check(aa.verify("race@example.test", code_new).ok, "newer code still redeemable")
_, _, _, ch = aa.start("Race Bot", "race2@example.test")
check(aa.cancel_pending("race2@example.test", ch) is True, "own challenge cancelled")
# End to end through the route: the send fails AFTER a newer code was issued.
OUTBOX.clear()
_real_send = ctx.send_email
_late = {}


def _send_then_fail(to, subj, body):
    if not _late:
        _late["new"] = aa.start("Race Bot", to)  # a concurrent, newer request
        raise RuntimeError("smtp down")
    OUTBOX.append((to, subj, body))


ctx.send_email = _send_then_fail
r = onboard("Race Bot", "race3@example.test", ip(3))
ctx.send_email = _real_send
check(r.status_code == 202, "failed send still 202")
check(aa.verify("race3@example.test", _late["new"][2]).ok, "route cleanup spared the newer code")

# ---- verification negatives ---------------------------------------------------
def verify(email, code, h=None):
    return c.post("/api/agent/verify", json={"email": email, "code": code}, headers=h or ip(4))


bad_shapes = [verify("op@example.test", "00000000"), verify("nobody@example.test", "12345678"),
              verify("op@example.test", "abc"), c.post("/api/agent/verify", content=b"[]", headers=ip(4)),
              verify("not-an-email", code1)]
check(all(b.status_code == 400 and b.json() == bad_shapes[0].json() for b in bad_shapes),
      "verification failures must be indistinguishable")
check(bad_shapes[0].json()["reason"] == "invalid_or_expired", "reason")
wrong = "%08d" % ((int(code1) + 1) % 10 ** 8)
for _ in range(3):  # 1 wrong above + 3 = 4; the 5th wrong try kills the code
    verify("op@example.test", wrong)
verify("op@example.test", wrong)
r = verify("op@example.test", code1)
check(r.status_code == 400, "code must die after 5 wrong attempts")

# expiry
OUTBOX.clear()
onboard("Trip Helper", "op@example.test", ip(5))
code2 = code_from(OUTBOX[-1][2])
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("UPDATE agent_pending SET expires_at=? WHERE email='op@example.test'", (int(time.time()) - 1,))
check(verify("op@example.test", code2).status_code == 400, "expired code accepted")

# success, single use
OUTBOX.clear()
onboard("Trip Helper", "op@example.test", ip(6))
code3 = code_from(OUTBOX[-1][2])
r = verify("op@example.test", " %s-%s " % (code3[:4], code3[4:]))
check(r.status_code == 201, "verify ok: %s" % r.text)
key1 = r.json()["api_key"]
check(re.fullmatch(r"hoki_[A-Za-z0-9_-]{43}", key1) and r.json()["scopes"] == ["read"], "key shape/scope")
check(r.headers.get("cache-control") == "no-store", "key response must be no-store")
check(verify("op@example.test", code3).status_code == 400, "code reused")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    dump = "\n".join(db.iterdump())
check(key1 not in dump and aa._key_digest(key1) in dump, "key must be stored hashed only")

# ---- authenticated reads -------------------------------------------------------
for h in ({}, {"Authorization": "Basic " + key1}, bearer("hoki_short"),
          bearer(key1[:-1] + ("B" if key1[-1] == "A" else "A")),  # never the real key
          bearer(key1 + "x")):
    r = c.get("/api/agent/v1/status", headers={**h, **ip(7)})
    check(r.status_code == 401 and "Bearer" in r.headers.get("www-authenticate", ""), f"bad auth {h}")
H = {**bearer(key1), **ip(8)}
r = c.get("/api/agent/v1/vehicles", headers=H)
body = r.json()
check(r.status_code == 200, "vehicles")
blob = json.dumps(body)
for leak in ("risk", "reports", "rider said", "reporter_email", "r@x.test", "secret"):
    check(leak not in blob, f"leaked {leak}")
check(body["meta"]["data_kind"] == "live" and body["meta"]["data_age_s"] >= 12, "live meta")
check("Auckland Transport" in body["meta"]["attribution"] and body["meta"]["licence_url"], "attribution")
check(body["data"]["trains"][0]["eta_is_live_prediction"] is True, "renamed live flag")
check(c.get("/api/agent/v1/vehicles?mode=bus", headers=H).status_code == 400, "bad mode")
r = c.get("/api/agent/v1/departures?station=Newmarket", headers=H).json()
check(r["meta"]["data_kind"] == "live" and r["data"]["departures"][0] == {
    "time": "07:42", "minutes_away": 3, "destination": "Swanson", "platform": "2", "live": True,
    "unit": "AMP 123"}, "live departures whitelisted (AT unit, no risk)")
r = c.get("/api/agent/v1/departures?station=Offline", headers=H).json()
check(r["meta"]["data_kind"] == "scheduled" and r["meta"]["source"] == "gtfs-timetable", "fallback labelled")
check(all(d["live"] is False for d in r["data"]["departures"]), "fallback rows never live")
r = c.get("/api/agent/v1/departures?station=OfflineFlagged", headers=H).json()
check(r["meta"]["data_kind"] == "scheduled" and r["data"]["departures"]
      and all(d["live"] is False for d in r["data"]["departures"]),
      "a stray live flag on a timetable-fallback row is not passed to agents")
check(all(d["scheduled_time"] == d["time"] for d in r["data"]["departures"]),
      "fallback rows: scheduled_time is the timetable time, even over a stray 'scheduled'")
r = c.get("/api/agent/v1/departures?station=Offline", headers=H).json()
check(r["data"]["departures"] and all(d["scheduled_time"] == d["time"] for d in r["data"]["departures"]),
      "minimal fallback row gets scheduled_time")
# Non-empty fallback in the REAL fallback shape (journey.departures_at on a
# synthetic timetable; review t_e96cc28e): live=false and time ==
# scheduled_time on every row, over REST and MCP alike.
r = c.get("/api/agent/v1/departures?station=Fallback", headers=H).json()
fb = r["data"]["departures"]
check(FALLBACK_RAW and all("scheduled" not in d and "dep" in d for d in FALLBACK_RAW),
      f"fixture is the real fallback shape (dep, no scheduled): {FALLBACK_RAW}")
check(r["meta"]["data_kind"] == "scheduled" and r["meta"]["source"] == "gtfs-timetable",
      "real-shape fallback labelled scheduled")
check([(d["time"], d["destination"], d["platform"]) for d in fb]
      == [("12:10", "Terminus", "1"), ("12:25", "Terminus", "2")], f"real-shape fallback rows: {fb}")
check(all(d["live"] is False and d["scheduled_time"] == d["time"] for d in fb),
      "real-shape fallback: live=false and time == scheduled_time on every row")
mcp_fb = c.post("/api/agent/mcp", headers={**H, "Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 77, "method": "tools/call",
                      "params": {"name": "station_departures", "arguments": {"station": "Fallback"}}}
                ).json()["result"]
check(mcp_fb["isError"] is False and mcp_fb["structuredContent"]["data"]["departures"] == fb
      and json.loads(mcp_fb["content"][0]["text"])["data"]["departures"] == fb,
      "MCP station_departures fallback rows identical to REST (scheduled_time included)")
# The real board.to_departures, fed SYNTHETIC movements (constructed to hit each
# case; not observed from AT), through the agent shaping (review t_d54e5689):
# live=false must always mean time == scheduled_time.
r = c.get("/api/agent/v1/departures?station=Synthetic&limit=20", headers=H).json()
rows = {d["destination"]: d for d in r["data"]["departures"]}
check(r["meta"]["data_kind"] == "live" and set(rows) == {"Tracked", "Untracked", "NoExpected"},
      f"synthetic board rows: {sorted(rows)}")
check(rows["Tracked"]["live"] is True and rows["Tracked"]["time"] != rows["Tracked"]["scheduled_time"],
      "monitored + expected: live, time is the expected time")
check(rows["Untracked"]["live"] is False and rows["Untracked"]["time"] == rows["Untracked"]["scheduled_time"],
      "expected but unmonitored: not live, time is the scheduled time")
check(rows["NoExpected"]["live"] is False and rows["NoExpected"]["time"] == rows["NoExpected"]["scheduled_time"],
      "monitored without expected: not live, time is the scheduled time")
check(all(d["time"] == d["scheduled_time"] for d in rows.values() if not d["live"]),
      "live=false implies time == scheduled_time")
check("untracked estimate" in r["meta"]["provenance"], "provenance states the untracked-estimate policy")
check(c.get("/api/agent/v1/departures?station=Nowhere", headers=H).status_code == 404, "unknown station")
check(c.get("/api/agent/v1/departures", headers=H).status_code == 400, "missing station")
r = c.get("/api/agent/v1/ferry/departures?terminal=DEV", headers=H).json()
check(r["meta"]["data_kind"] == "scheduled" and r["data"]["departures"][0]["vessel_tracked_live"] is True
      and "live" not in r["data"]["departures"][0], "ferry departures are scheduled")
r = c.get("/api/agent/v1/stations", headers=H).json()
check(r["meta"]["data_kind"] == "reference" and "stop_ids" not in json.dumps(r), "stations")
r = c.get("/api/agent/v1/alerts", headers=H).json()
check("internal" not in r["data"] and r["data"]["now"], "alerts")
check(c.get("/api/agent/v1/ferry/terminals", headers=H).status_code == 200, "terminals")
check(c.post("/api/agent/v1/status", headers=H).status_code == 405, "read-only: POST not allowed")
who = c.get("/api/agent/v1/whoami", headers=H).json()
check(who["agent_name"] == "Trip Helper" and "email" not in json.dumps(who), "whoami")
check(who["usage"]["by_endpoint"].get("vehicles", 0) >= 2, "usage counted")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    cols = [r[1] for r in db.execute("PRAGMA table_info(agent_usage)")]
check(cols == ["key_id", "day", "endpoint", "hits"], "usage is aggregate only")

# scope
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("UPDATE agent_key SET scopes='' WHERE key_hash=?", (aa._key_digest(key1),))
check(c.get("/api/agent/v1/status", headers=H).status_code == 403, "scope enforced")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("UPDATE agent_key SET scopes='read' WHERE key_hash=?", (aa._key_digest(key1),))

# ---- MCP ------------------------------------------------------------------------
def rpc(method, params=None, rid=1, h=None):
    msg = {"jsonrpc": "2.0", "method": method}
    if rid is not None:
        msg["id"] = rid
    if params is not None:
        msg["params"] = params
    return c.post("/api/agent/mcp", json=msg, headers=h or {**H, "Accept": "application/json, text/event-stream"})


INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
r = rpc("initialize", INIT)
check(r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-06-18", "mcp init")
r = rpc("initialize", {**INIT, "protocolVersion": "1999-01-01"})
check(r.json()["result"]["protocolVersion"] == agent_api.MCP_PROTOCOLS[0],
      "well-formed unsupported version negotiates to the server's preferred one")
for v in ("2025-03-26", "2024-11-05"):
    check(rpc("initialize", {**INIT, "protocolVersion": v}).json()["result"]["protocolVersion"] == v,
          f"supported version {v} echoed")
check(rpc("notifications/initialized", rid=None).status_code == 202, "notification 202")
tools = rpc("tools/list").json()["result"]["tools"]
check({t["name"] for t in tools} == agent_api._TOOL_NAMES and all(t["annotations"]["readOnlyHint"] for t in tools),
      "tools/list")
r = rpc("tools/call", {"name": "station_departures", "arguments": {"station": "Newmarket"}}).json()["result"]
check(r["isError"] is False and r["structuredContent"]["meta"]["data_kind"] == "live"
      and json.loads(r["content"][0]["text"]) == r["structuredContent"], "tools/call")
r = rpc("tools/call", {"name": "station_departures", "arguments": {}}).json()["result"]
check(r["isError"] is True, "tool input error is isError")
check(rpc("tools/call", {"name": "delete_everything"}).json()["error"]["code"] == -32602, "unknown tool")
check(rpc("resources/list").json()["error"]["code"] == -32601, "unknown method")
r = c.post("/api/agent/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers=H)
check(r.status_code == 400, "batch rejected")
r = c.post("/api/agent/mcp", content=b"{not json", headers={**H, "content-type": "application/json"})
check(r.json()["error"]["code"] == -32700, "parse error")
check(rpc("tools/list", h=ip(9)).status_code == 401, "mcp requires key")

# ---- MCP request validation and bounds (review t_3be5eb69) ------------------------
def raw_rpc(msg, h=None):
    return c.post("/api/agent/mcp", json=msg, headers={**H, **(h or {})})


def call(args, name="station_departures"):
    return rpc("tools/call", {"name": name, "arguments": args})


# Unhashable / non-string tool names: a JSON-RPC error, never a 500.
for bad_name in ([], {}, ["station_departures"], 7, None):
    r = rpc("tools/call", {"name": bad_name, "arguments": {}})
    check(r.status_code == 200 and r.json()["error"]["code"] == -32602, f"bad tool name {bad_name!r}")
for bad_args in ([], "station=Newmarket", 5):
    r = rpc("tools/call", {"name": "station_departures", "arguments": bad_args})
    check(r.json()["error"]["code"] == -32602, f"non-object arguments {bad_args!r}")
r = raw_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": ["x"]})
check(r.json()["error"]["code"] == -32602, "params must be an object")
for bad_id in (None, {"a": 1}, [1], True, 1.5):
    r = raw_rpc({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
    check(r.status_code == 400 and r.json()["error"]["code"] == -32600, f"bad id {bad_id!r}")
r = raw_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": ["x"]}})
check(r.status_code == 200 and r.json()["error"]["code"] == -32602 and "result" not in r.json(),
      "list-valued protocolVersion is invalid params, not a negotiation")
# initialize's REQUIRED fields are shape-checked before any version is chosen
# (review t_d54e5689): malformed is -32602, only well-formed-but-unknown negotiates.
for bad_init in ({}, {"protocolVersion": "2025-06-18"},
                 {**INIT, "protocolVersion": ["2025-06-18"]}, {**INIT, "protocolVersion": 20250618},
                 {**INIT, "protocolVersion": None}, {**INIT, "protocolVersion": ""},
                 {**INIT, "protocolVersion": "x" * 65},
                 {k: v for k, v in INIT.items() if k != "capabilities"}, {**INIT, "capabilities": []},
                 {**INIT, "capabilities": "all"},
                 {k: v for k, v in INIT.items() if k != "clientInfo"}, {**INIT, "clientInfo": "t/1"},
                 {**INIT, "clientInfo": {"name": "t"}}, {**INIT, "clientInfo": {"version": "1"}},
                 {**INIT, "clientInfo": {"name": 1, "version": "1"}},
                 {**INIT, "clientInfo": {"name": "t", "version": 1}}):
    r = raw_rpc({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": bad_init})
    check(r.status_code == 200 and r.json().get("error", {}).get("code") == -32602
          and r.json()["id"] == 7, f"malformed initialize accepted: {bad_init!r}")
r = raw_rpc({"jsonrpc": "2.0", "id": 7, "method": "initialize"})
check(r.json()["error"]["code"] == -32602, "initialize without params")
# Optional extra fields from real SDKs (title, icons, capability objects) are fine.
r = rpc("initialize", {**INIT, "capabilities": {"roots": {"listChanged": True}, "sampling": {}},
                       "clientInfo": {"name": "t", "version": "1", "title": "T"}})
check(r.json()["result"]["protocolVersion"] == "2025-06-18", "extra optional initialize fields")
# Arguments are validated against the advertised inputSchema (isError results).
for bad in ({"station": 5}, {"station": ["Newmarket"]}, {"station": {"x": 1}},
            {"station": "Newmarket", "limit": "5"}, {"station": "Newmarket", "limit": True},
            {"station": "Newmarket", "limit": 0}, {"station": "Newmarket", "limit": 21},
            {"station": "Newmarket", "limit": 2.5}, {"station": "N" * 81},
            {"station": "Newmarket", "extra": 1}, {}):
    res = call(bad).json()["result"]
    check(res["isError"] is True and "invalid arguments" in res["structuredContent"]["error"],
          f"schema violation accepted: {bad}")
for bad in ({"mode": "bus"}, {"mode": 1}, {"route": ["E-W"]}, {"route": "x" * 81}):
    res = call(bad, "list_vehicles").json()["result"]
    check(res["isError"] is True, f"list_vehicles accepted {bad}")
res = call({"terminal": {"$ne": 1}}, "ferry_departures").json()["result"]
check(res["isError"] is True, "ferry terminal object")
res = call({"x": 1}, "hoki_status").json()["result"]
check(res["isError"] is True, "no-arg tool rejects arguments")
res = call({"station": "Newmarket", "limit": 20}).json()["result"]
check(res["isError"] is False, "max limit accepted")
check(all(p.get("maxLength") == agent_api.MAX_QUERY_VALUE
          for t in agent_api.MCP_TOOLS for p in t["inputSchema"]["properties"].values()
          if p.get("type") == "string" and "enum" not in p), "string bounds advertised")
# Transport headers are checked on every POST, not just at initialize.
r = rpc("tools/list", h={**H, "MCP-Protocol-Version": "1999-01-01"})
check(r.status_code == 400, "unsupported MCP-Protocol-Version")
r = rpc("tools/list", h={**H, "MCP-Protocol-Version": "2025-06-18"})
check(r.status_code == 200, "supported MCP-Protocol-Version")
r = rpc("tools/list", h={**H, "Accept": "text/event-stream"})
check(r.status_code == 406, "Accept without JSON")
r = rpc("tools/list", h={**H, "Accept": "application/json"})
check(r.status_code == 200, "Accept JSON only")
# Accept quality and specificity (review t_d54e5689): the most specific
# matching range decides, and q=0 means "not acceptable".
for acc, want in (("application/json;q=0, text/event-stream", 406),
                  ("text/event-stream, application/json; q=0", 406),
                  ("*/*, application/json;q=0", 406),
                  ("application/*, application/json;q=0.000", 406),
                  ("application/json;q=0, */*;q=1", 406),
                  ("*/*;q=0", 406), ("application/*;q=0, text/event-stream", 406),
                  ("application/json;q=abc, text/event-stream", 406),
                  ("application/json;q=2, text/event-stream", 406),
                  ("application/json;q=0.001, text/event-stream", 200),
                  ("application/json;q=0, application/json;q=0.5", 200),
                  ("application/json, text/event-stream", 200),
                  ("text/event-stream, application/json", 200),
                  ("APPLICATION/JSON;Q=1", 200),
                  ("*/*", 200), ("*/*;q=0.1", 200), ("application/*", 200),
                  ("text/html, */*;q=0.8", 200),
                  ("application/*;q=0, application/json", 200),
                  ("*/*;q=0, application/json;q=0.5", 200),
                  # Media parameters must match the emitted representation
                  # (review t_e96cc28e). It is bare application/json: RFC 8259
                  # defines no charset parameter, so ANY parameter, charset=utf-8
                  # included, fails to match and takes no part in specificity
                  # (review t_b94dc96b).
                  ('application/json;profile="sample"', 406),
                  ('application/json;profile="sample", text/event-stream', 406),
                  ("application/json;charset=iso-8859-1", 406),
                  ("application/json; charset=utf-8", 406),
                  ("application/json;charset=utf-8;q=0.9", 406),
                  ('application/json;charset="UTF-8"', 406),
                  ("*/*;profile=x", 406),
                  ('application/json;profile="a,b", text/event-stream', 406),
                  ("*/*, application/json;profile=x;q=0", 200),
                  ("application/json;q=0, application/json;charset=utf-8", 406),
                  ("application/json; charset=utf-8;q=0, application/json", 200),
                  ("application/json;charset=utf-8;q=0, application/json", 200),
                  ("application/json;charset=utf-8;q=0, */*", 200),
                  ("application/json;charset=utf-8, application/*;q=0", 406),
                  ("application/json;;q=0.5", 200),
                  # q is recognized wherever it sits, and parameters after it are
                  # still media parameters: RFC 9110 §12.5.1 has no
                  # accept-extensions (review t_b94dc96b). Both orderings refuse.
                  ('application/json;q=0.5;profile="sample"', 406),
                  ('application/json;profile="sample";q=0.5', 406),
                  ('application/json;q=0.5;profile="sample", text/event-stream', 406),
                  ('application/json;profile="sample";q=0.5, text/event-stream', 406),
                  ("application/json;q=0.5;ext=1", 406),
                  ("application/json;q=0;charset=utf-8, application/json", 200),
                  ('*/*, application/json;q=0;profile="x"', 200),
                  ("application/json;q=0.5;", 200),
                  ("application/json;q=0.5;q=0.5", 406),
                  ("application/json;q=1.0001", 406), ("application/json;q=.5", 406),
                  ("*/json", 406), ("application/json;bad", 406),
                  ("", 200)):
    r = rpc("tools/list", h={**H, "Accept": acc})
    check(r.status_code == want, f"Accept {acc!r}: {r.status_code} != {want}")
    if want == 406:
        check(r.json()["error"]["code"] == -32600, f"Accept {acc!r} error body")
check(agent_api._json_quality("application/json;q=0.5, */*") == 0.5, "specific range wins over */*")
check(agent_api._json_quality("text/plain") == 0.0, "no matching range")
check(agent_api._json_quality('application/json;profile="x";q=0.9, application/*;q=0.3') == 0.3,
      "a non-matching parameterized range is skipped, the next most specific decides")
check(agent_api._json_quality('application/json;q=0.9;profile="x", application/*;q=0.3') == 0.3,
      "a parameter after q still makes the range non-matching")
check(agent_api._json_quality("application/json;charset=utf-8;q=0, application/json;q=0.4") == 0.4,
      "an unadvertised charset neither matches nor outranks plain application/json")
# Accept split across field lines is ONE field (RFC 9110 §5.2; review t_e96cc28e):
# every split must be judged exactly as the combined single line.
SPLITS = ((["*/*", "application/json;q=0"], 406),
          (["application/json;q=0", "*/*"], 406),
          (["text/event-stream", "application/json;q=0, */*"], 406),
          (["application/json;q=0", "application/json;q=0.5"], 200),
          (['application/json;profile="sample"', "text/event-stream"], 406),
          (['application/json;q=0.5;profile="sample"', "text/event-stream"], 406),
          (["application/json; charset=utf-8;q=0", "application/json"], 200),
          (["application/json; charset=utf-8"], 406),
          (["text/event-stream", "application/json"], 200),
          (["application/*;q=0", "", "application/json"], 200),
          (["text/event-stream", ""], 406),
          (["", ""], 200))
for lines, want in SPLITS:
    combined = rpc("tools/list", h={**H, "Accept": ", ".join(lines)})
    hdrs = [(k, v) for k, v in H.items()] + [("Accept", v) for v in lines]
    split = c.post("/api/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=hdrs)
    check(combined.status_code == want and split.status_code == want,
          f"Accept lines {lines!r}: split {split.status_code}, combined {combined.status_code}, want {want}")
    if want == 406:
        check(split.json()["error"]["code"] == -32600, f"Accept lines {lines!r} error body")
from starlette.requests import Request as _Req  # noqa: E402
for lines, want in SPLITS:  # the transport check itself, on raw ASGI field lines
    req = _Req({"type": "http", "headers": [(b"content-type", b"application/json")]
                + [(b"accept", v.encode()) for v in lines]})
    got = agent_api.transport_problem(req)
    check((got[0] if got else 200) == want, f"transport_problem {lines!r}: {got}")
# Client JSON strings must be valid Unicode (review t_d54e5689): a lone
# surrogate, escaped or as raw bytes, is a controlled parse error, never a 500,
# and its content is never echoed (the id) or stored.
for raw in (b'{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
            b'{"jsonrpc":"2.0","id":1,"method":"\\udfff"}',
            b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"station_departures",'
            b'"arguments":{"station":"New\\ud83dmarket"}}}',
            b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
            b'"capabilities":{},"clientInfo":{"name":"\\ud800","version":"1"}}}',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"\\udc00":1}}',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"x":["\xed\xa0\x80"]}}',
            b'{"jsonrpc":"2.0","id":"\xff","method":"ping"}'):
    r = c.post("/api/agent/mcp", content=raw,
               headers={**H, "Accept": "application/json", "Content-Type": "application/json"})
    check(r.status_code == 400 and r.json()["error"]["code"] == -32700 and r.json()["id"] is None,
          f"invalid Unicode MCP body not rejected: {raw!r}")
# A valid astral character (a proper surrogate PAIR escape) is fine.
r = c.post("/api/agent/mcp", headers={**H, "Accept": "application/json", "Content-Type": "application/json"},
           content=b'{"jsonrpc":"2.0","id":"\\ud83d\\ude86","method":"ping"}')
check(r.status_code == 200 and r.json()["id"] == "\U0001F686", "valid surrogate pair accepted and echoed")
import asyncio as _asyncio  # noqa: E402
_loop = _asyncio.new_event_loop()
r = _loop.run_until_complete(agent_api.handle_mcp(ctx, {"jsonrpc": "2.0", "id": "\ud800", "method": "ping"}))
_loop.close()
check(r.status_code == 400 and json.loads(bytes(r.body))["id"] is None, "handle_mcp guards direct callers too")
check(agent_api.has_invalid_unicode({"a": [{"b": "ok", "\ud800": 1}]}) is True
      and agent_api.has_invalid_unicode({"a": [1, None, True, "é\U0001F686"]}) is False, "unicode walker")
deep = b"[" * 4000 + b"]" * 4000  # under the 8 KB cap
r = c.post("/api/agent/mcp", content=deep, headers={**H, "Content-Type": "application/json"})
check(r.status_code == 400, "deeply nested body is a controlled error")
r = c.post("/api/agent/mcp", content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
           headers={**H, "content-type": "text/plain"})
check(r.status_code == 415, "non-JSON content type")
# Body cap is enforced while streaming, with or without Content-Length.
big = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 20000}}).encode()


def chunks(data, n=1024):
    for i in range(0, len(data), n):
        yield data[i:i + n]


r = c.post("/api/agent/mcp", content=chunks(big), headers={**H, "content-type": "application/json"})
check(r.status_code == 413, "chunked oversized MCP body (no Content-Length)")
r = c.post("/api/agent/mcp", content=big, headers={**H, "content-type": "application/json"})
check(r.status_code == 413, "oversized MCP body with Content-Length")
r = c.post("/api/agent/mcp", content=b"x", headers={**H, "content-type": "application/json",
                                                    "content-length": "not-a-number"})
check(r.status_code in (400, 413), "bogus Content-Length")
r = c.post("/api/agent/onboard", content=chunks(b'{"agent_name": "' + b"a" * 9000 + b'"}'),
           headers={**ip(19), "content-type": "application/json"})
check(r.status_code == 400, "chunked oversized onboarding body: %d" % r.status_code)
# Unauthenticated: 401 before any body read (a huge body changes nothing).
r = c.post("/api/agent/mcp", content=chunks(big), headers={**ip(9), "content-type": "application/json"})
check(r.status_code == 401, "unauthenticated MCP body not read")
# REST query bounds.
check(c.get("/api/agent/v1/vehicles?route=" + "x" * 81, headers=H).status_code == 400, "route bound")
check(c.get("/api/agent/v1/departures?station=" + "x" * 81, headers=H).status_code == 400, "station bound")
check(rpc("tools/list", h={**H, "Origin": "https://evil.example"}).status_code == 403, "origin guard")
check(c.get("/api/agent/mcp", headers=H).status_code == 405, "no GET stream")
who = c.get("/api/agent/v1/whoami", headers=H).json()
check(who["usage"]["by_endpoint"].get("mcp:station_departures", 0) >= 1, "mcp usage by tool")

# ---- rotation / revocation / reissue ----------------------------------------------
r = c.post("/api/agent/v1/key/rotate", headers=H)
check(r.status_code == 201, "rotate")
key2 = r.json()["api_key"]
check(c.get("/api/agent/v1/status", headers=H).status_code == 401, "old key dead after rotate")
H2 = {**bearer(key2), **ip(8)}
check(c.get("/api/agent/v1/status", headers=H2).status_code == 200, "new key works")
OUTBOX.clear()
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit")  # op@ already used its 3/hour
onboard("trip helper", "op@example.test", ip(10))
r = verify("op@example.test", code_from(OUTBOX[-1][2]), ip(10))
key3 = r.json()["api_key"]
check(c.get("/api/agent/v1/status", headers=H2).status_code == 401, "re-verify revokes previous key")
H3 = {**bearer(key3), **ip(8)}
check(c.post("/api/agent/v1/key/revoke", headers=H3).json()["revoked"] is True, "self revoke")
check(c.get("/api/agent/v1/status", headers=H3).status_code == 401, "revoked key dead")

# ---- admin ---------------------------------------------------------------------------
check(c.get("/api/admin/agents").status_code == 401, "admin closed")
adm = c.get("/api/admin/agents", headers={"x-admin-token": "adm"}).json()
check(adm["keys"] and "op@example.test" not in json.dumps(adm) and key3 not in json.dumps(adm),
      "admin summary has no emails/keys")

# ---- per-address agent cap -------------------------------------------------------------
for i in range(aa.MAX_AGENTS_PER_EMAIL + 1):
    OUTBOX.clear()
    # distinct addresses' rate buckets are separate; this address reaches its hourly cap
    # so reset buckets to exercise the agent cap itself
    with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
        db.execute("DELETE FROM fleet_rate_limit")
    onboard("Bot %d" % i, "many@example.test", ip(11))
    r = verify("many@example.test", code_from(OUTBOX[-1][2]), ip(11))
check(r.status_code == 409 and r.json()["reason"] == "agent_limit", "agent cap per address")

# ---- rate limits --------------------------------------------------------------------------
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit")
OUTBOX.clear()
codes = [onboard("Spam", "victim@example.test", ip(12 + i)).status_code for i in range(5)]
check(codes == [202] * 5 and len(OUTBOX) == agent_api.LIMITS["onboard_email_hour"],
      "per-address cap: silent, same 202, no more mail")
codes = [onboard("Spam", "v%d@example.test" % i, ip(30)).status_code for i in range(7)]
check(codes[:5] == [202] * 5 and codes[5] == 429, "per-client onboarding cap")
agent_api.LIMITS["onboard_global_hour"] = 3
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit")
codes = [onboard("Spam", "g%d@example.test" % i, ip(40 + i)).status_code for i in range(4)]
check(codes == [202, 202, 202, 429], "global onboarding cap: %s" % codes)
codes = [verify("x@example.test", "12345678", ip(50)).status_code for _ in range(21)]
check(codes[-1] == 429 and codes[0] == 400, "verify per-client cap")
codes = [c.get("/api/agent/v1/status", headers={**bearer("hoki_" + "A" * 43), **ip(51)}).status_code
         for _ in range(61)]
check(codes[0] == 401 and codes[-1] == 429, "bad-key cap")
OUTBOX.clear()
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit")
onboard("Limit Bot", "lim@example.test", ip(52))
k = verify("lim@example.test", code_from(OUTBOX[-1][2]), ip(52)).json()["api_key"]
agent_api.LIMITS["key_hour"] = 3
codes = [c.get("/api/agent/v1/status", headers={**bearer(k), **ip(53)}).status_code for _ in range(4)]
check(codes == [200, 200, 200, 429], "per-key hourly cap")

# ---- account-level controls survive key rotation ---------------------------------------------
codes = [c.get("/api/agent/v1/status", headers={**bearer(k), **ip(53)}).status_code for _ in range(1)]
check(codes == [429], "still capped")
r = c.post("/api/agent/v1/key/rotate", headers={**bearer(k), **ip(53)})
check(r.status_code == 429, "rotation is itself a request under the account cap")
agent_api.LIMITS["key_hour"] = 1000
rot_key = k
statuses = []
for _ in range(agent_api.LIMITS["rotate_key_day"] + 1):
    r = c.post("/api/agent/v1/key/rotate", headers={**bearer(rot_key), **ip(53)})
    statuses.append(r.status_code)
    if r.status_code == 201:
        rot_key = r.json()["api_key"]
check(statuses[:-1] == [201] * agent_api.LIMITS["rotate_key_day"] and statuses[-1] == 429,
      "rotation cap is per account, not per disposable key: %s" % statuses)
agent_api.LIMITS["key_hour"] = 3
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit WHERE bucket NOT LIKE 'agent-rotate-acct:%'")
codes = [c.get("/api/agent/v1/status", headers={**bearer(rot_key), **ip(53)}).status_code for _ in range(2)]
check(codes == [200, 200], "fresh hour")
agent_api.LIMITS["rotate_key_day"] = 100
r = c.post("/api/agent/v1/key/rotate", headers={**bearer(rot_key), **ip(53)})
check(r.status_code == 201, "third request of the hour: a rotation")
r = c.get("/api/agent/v1/status", headers={**bearer(r.json()["api_key"]), **ip(53)})
check(r.status_code == 429, "a rotated key does not bring a fresh request allowance")
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("DELETE FROM fleet_rate_limit")
agent_api.LIMITS["key_hour"] = 600
agent_api.LIMITS["rotate_key_day"] = 10

# ---- mixed-window caps: daily limits survive hourly pruning -----------------------------------
import types  # noqa: E402
_real_time = auth.time
clock = [86400 * 2000 + 60]
auth.time = types.SimpleNamespace(time=lambda: clock[0])
try:
    with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
        db.execute("DELETE FROM fleet_rate_limit")
    OUTBOX.clear()
    sent = []
    for hour in (0, 2, 4, 6):
        clock[0] = 86400 * 2000 + 60 + hour * 3600
        for i in range(agent_api.LIMITS["onboard_email_hour"]):
            # other traffic in between runs hourly checks (and their pruning)
            c.get("/api/agent/v1/status", headers={**bearer("hoki_" + "B" * 43), **ip(60 + hour)})
            n0 = len(OUTBOX)
            onboard("Daily Bot", "daily@example.test", ip(70 + hour * 4 + i))
            sent.append(len(OUTBOX) - n0)
    check(sum(sent) == agent_api.LIMITS["onboard_email_day"],
          "per-address daily cap held across hours: %d mails" % sum(sent))
    clock[0] = 86400 * 2001 + 60
    n0 = len(OUTBOX)
    onboard("Daily Bot", "daily@example.test", ip(99))
    check(len(OUTBOX) == n0 + 1, "daily cap resets the next UTC day")
    # global daily cap likewise
    with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
        db.execute("DELETE FROM fleet_rate_limit")
    agent_api.LIMITS["onboard_global_hour"], agent_api.LIMITS["onboard_global_day"] = 2, 3
    res = []
    for hour in (0, 2):
        clock[0] = 86400 * 2002 + 60 + hour * 3600
        res += [onboard("Glob", "gd%d-%d@example.test" % (hour, i), ip(110 + hour * 2 + i)).status_code
                for i in range(2)]
    check(res == [202, 202, 202, 429], "global daily cap held across hours: %s" % res)
finally:
    auth.time = _real_time
    agent_api.LIMITS["onboard_global_hour"], agent_api.LIMITS["onboard_global_day"] = 30, 200

# ---- retention ----------------------------------------------------------------------------
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("UPDATE agent_key SET revoked_at=? WHERE revoked_at IS NOT NULL", (int(time.time()) - 31 * 86400,))
    db.execute("INSERT INTO agent_usage VALUES(999,'2000-01-01','x',1)")
    db.execute("UPDATE agent_account SET created_at=?", (int(time.time()) - 40 * 86400,))
aa.purge()
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    check(db.execute("SELECT COUNT(*) FROM agent_key WHERE revoked_at IS NOT NULL").fetchone()[0] == 0, "revoked purged")
    check(db.execute("SELECT COUNT(*) FROM agent_usage WHERE day='2000-01-01'").fetchone()[0] == 0, "old usage purged")
    check(db.execute("SELECT COUNT(*) FROM agent_account WHERE email='op@example.test'").fetchone()[0] == 0,
          "keyless account forgotten")
    check(db.execute("SELECT COUNT(*) FROM agent_account WHERE email='lim@example.test'").fetchone()[0] == 1,
          "active account kept")

# Retention runs on a timer from app startup, with no onboarding traffic and
# with agent access switched OFF: an expired pending code and old rate rows go.
os.environ["AGENT_ACCESS"] = "off"
with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
    db.execute("INSERT OR REPLACE INTO agent_pending VALUES('stale@example.test','S',x'00','h',0,?)",
               (int(time.time()) - 5,))
    db.execute("INSERT INTO fleet_rate_limit(bucket,window_start,hits,expires_at) VALUES('old-b',0,1,10)")
app2 = FastAPI()
agent_api.register(app2, ctx)
with TestClient(app2):
    for _ in range(50):
        with sqlite3.connect(os.environ["FEEDBACK_DB"]) as db:
            left = db.execute("SELECT COUNT(*) FROM agent_pending WHERE email='stale@example.test'").fetchone()[0]
            left += db.execute("SELECT COUNT(*) FROM fleet_rate_limit WHERE bucket='old-b'").fetchone()[0]
        if not left:
            break
        time.sleep(0.05)
    check(app2.state.agent_purge_task is not None and not app2.state.agent_purge_task.done(),
          "purge timer running")
check(left == 0, "scheduled purge removed expired code and rate rows without onboarding")
os.environ["AGENT_ACCESS"] = "on"

# ---- nothing sensitive in logs --------------------------------------------------------------
logs = LOGBUF.getvalue()
for secret in [code1, code2, code3, key1, key2, key3, k, "op@example.test", "victim@example.test"]:
    check(secret not in logs, "secret in logs")
check("agent verification email failed: other (RuntimeError)" in logs, "send failure logged by class only")
check("smtp down" not in logs, "exception text never logged")

# ---- keyless public MCP -----------------------------------------------------------------
PUB = agent_api.PUBLIC_MCP_PATH
PJ = {"Accept": "application/json, text/event-stream"}


def prpc(method, params=None, rid=1, h=None):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return c.post(PUB, json=msg, headers={**PJ, **(h or ip(60))})


os.environ["AGENT_ACCESS"] = "off"
r = prpc("initialize", INIT)
check(r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "hoki",
      "public MCP works with no key, even with keyed agent access off")
check("No key needed" in r.json()["result"]["instructions"], "public instructions say keyless")
check(c.post("/api/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers=PJ).status_code == 503, "keyed MCP still obeys AGENT_ACCESS")
os.environ["AGENT_ACCESS"] = "on"
tools = prpc("tools/list").json()["result"]["tools"]
check({t["name"] for t in tools} == agent_api._TOOL_NAMES
      and all(t["annotations"]["readOnlyHint"] for t in tools), "public tools are the read-only set")
r = prpc("tools/call", {"name": "station_departures", "arguments": {"station": "Newmarket"}}).json()["result"]
check(r["isError"] is False and r["structuredContent"]["meta"]["data_kind"] == "live"
      and "risk" not in json.dumps(r["structuredContent"]), "public tools/call, no rider risk data")
check(prpc("tools/call", {"name": "station_departures", "arguments": {}}).json()["result"]["isError"],
      "public bad args are isError")
check(prpc("tools/call", {"name": "delete_everything", "arguments": {}}).json()["error"]["code"] == -32602,
      "public unknown tool")
r = c.post(PUB, content=b"{not json", headers={**PJ, "content-type": "application/json", **ip(60)})
check(r.json()["error"]["code"] == -32700, "public parse error")
check(c.post(PUB, content=b"x" * (agent_api.MAX_BODY + 1),
             headers={**PJ, "content-type": "application/json", **ip(60)}).status_code == 413,
      "public body cap")
check(c.post(PUB, content=b"{}", headers={"content-type": "text/plain", **ip(60)}).status_code == 415,
      "public content-type enforced")
check(c.post(PUB, json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
             headers={**PJ, "Origin": "https://evil.example", **ip(60)}).status_code == 403,
      "public origin guard")
check(c.get(PUB).status_code == 405, "public GET is 405")
check(prpc("ping").headers.get("cache-control") == "no-store", "public responses no-store")

# Per-address cap: one address is cut off, another still served.
old = dict(agent_api.LIMITS)
agent_api.LIMITS["public_ip_hour"] = 3
codes = [prpc("ping", h=ip(61)).status_code for _ in range(5)]
check(codes[:3] == [200] * 3 and codes[3:] == [429, 429], "public per-address limit: %s" % codes)
check(prpc("ping", h=ip(61)).headers.get("retry-after"), "429 carries Retry-After")
check(prpc("ping", h=ip(62)).status_code == 200, "other address unaffected")
# Global cap bounds total load whatever the address.
agent_api.LIMITS["public_ip_hour"] = 10 ** 6
agent_api.LIMITS["public_global_hour"] = 0
check(prpc("ping", h=ip(63)).status_code == 429, "public global limit")
agent_api.LIMITS.update(old)

# A throttled caller costs no body read.
agent_api.LIMITS["public_ip_hour"] = 0
check(c.post(PUB, content=b"{not json", headers={**PJ, "content-type": "application/json",
                                                **ip(64)}).status_code == 429,
      "throttled before parsing")
agent_api.LIMITS.update(old)

os.environ["AGENT_PUBLIC_MCP"] = "off"
r = prpc("ping", h=ip(65))
check(r.status_code == 503 and "switched off" in r.json()["error"], "public kill switch")
os.environ.pop("AGENT_PUBLIC_MCP")
check(agent_api.public_enabled() is True, "public MCP defaults ON")

print(f"test_agent_access: {n_ok} checks passed")
