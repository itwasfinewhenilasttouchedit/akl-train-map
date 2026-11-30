"""Which adaptive dimensions does the FREE plan actually permit? Test one at a
time -- a single gated field fails the whole query, so batching hides what is
available. Usage: cf_dims.py <token_file>"""
import datetime as dt
import json
import sys
import urllib.request

GQL = "https://api.cloudflare.com/client/v4/graphql"
REST = "https://api.cloudflare.com/client/v4"
tok = open(sys.argv[1]).read().strip()
H = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def post(p):
    r = urllib.request.Request(GQL, data=json.dumps(p).encode(), headers=H,
                               method="POST")
    with urllib.request.urlopen(r, timeout=30) as x:
        return json.loads(x.read())


def get(p):
    r = urllib.request.Request(REST + p, headers=H)
    with urllib.request.urlopen(r, timeout=20) as x:
        return json.loads(x.read())


zid = get("/zones?name=hoki.co.nz")["result"][0]["id"]
since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)) \
    .strftime("%Y-%m-%dT%H:%M:%SZ")

CANDIDATES = ["clientIP", "clientAsn", "clientASNDescription",
              "clientCountryName", "botScore", "botScoreBucketBy10",
              "clientRequestHTTPHost", "clientRequestPath",
              "clientDeviceType", "userAgentBrowser", "clientRefererHost",
              "edgeResponseStatus", "cacheStatus"]

for dim in CANDIDATES:
    q = """
    query($zid: String!, $since: Time!) {
      viewer { zones(filter: {zoneTag: $zid}) {
        httpRequestsAdaptiveGroups(limit: 3, filter: {datetime_geq: $since},
            orderBy: [count_DESC]) { count dimensions { %s } }
      } }
    }""" % dim
    try:
        d = post({"query": q, "variables": {"zid": zid, "since": since}})
    except Exception as e:
        print(f"  {dim:26} EXC {e}")
        continue
    if d.get("errors"):
        msg = d["errors"][0].get("message", "?")
        state = "GATED" if "does not have access" in msg else "NO-FIELD"
        print(f"  {dim:26} {state}")
    else:
        rows = d["data"]["viewer"]["zones"][0]["httpRequestsAdaptiveGroups"]
        sample = [r["dimensions"][dim] for r in rows]
        print(f"  {dim:26} OK     sample={sample}")
