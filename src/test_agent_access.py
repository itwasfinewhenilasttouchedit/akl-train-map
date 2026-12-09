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
    return 200, {"station": station, "source": "at-live", "departures": [
        {"dep": "07:42", "mins_away": 3, "dest": "Swanson", "live": True, "platform": "2",
         "risk": {"unit": "AMP 123", "score": 0.7, "reports": 4}}][:limit]}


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
for h in ({}, {"Authorization": "Basic " + key1}, bearer("hoki_short"), bearer(key1[:-1] + "A"),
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
    "unit": "AMP 123"}, "live departures whitelisted (unit only from risk)")
r = c.get("/api/agent/v1/departures?station=Offline", headers=H).json()
check(r["meta"]["data_kind"] == "scheduled" and r["meta"]["source"] == "gtfs-timetable", "fallback labelled")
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


r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}})
check(r.status_code == 200 and r.json()["result"]["protocolVersion"] == "2025-06-18", "mcp init")
check(rpc("initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"]
      in agent_api.MCP_PROTOCOLS, "mcp version negotiation")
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
r = c.post("/api/agent/mcp", content=b"{not json", headers=H)
check(r.json()["error"]["code"] == -32700, "parse error")
check(rpc("tools/list", h=ip(9)).status_code == 401, "mcp requires key")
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

# ---- nothing sensitive in logs --------------------------------------------------------------
logs = LOGBUF.getvalue()
for secret in [code1, code2, code3, key1, key2, key3, k, "op@example.test", "victim@example.test"]:
    check(secret not in logs, "secret in logs")
check("agent verification email failed: RuntimeError" in logs, "send failure logged by type only")

print(f"test_agent_access: {n_ok} checks passed")
