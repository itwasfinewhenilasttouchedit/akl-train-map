"""What geo/IP dimensions will this Cloudflare plan actually give us?

Analytics aggregates (httpRequests1dGroups) carry country only. City/ASN live
on httpRequestsAdaptiveGroups, and client IP only on firewall/logpush — all of
which are plan-gated. Rather than guess, introspect the schema and then try the
real queries, reporting exactly which fail and why.

Usage: cf_geo_probe.py <token_file>
"""
import json
import sys
import urllib.request

GQL = "https://api.cloudflare.com/client/v4/graphql"
REST = "https://api.cloudflare.com/client/v4"
tok = open(sys.argv[1]).read().strip()
H = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def post(payload):
    req = urllib.request.Request(GQL, data=json.dumps(payload).encode(),
                                 headers=H, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def get(path):
    req = urllib.request.Request(REST + path, headers=H)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


zid = get("/zones?name=hoki.co.nz")["result"][0]["id"]

# 1. Which *Groups datasets does this zone expose at all?
q = """{ __type(name: "Zone") { fields { name } } }"""
d = post({"query": q})
fields = [f["name"] for f in (d.get("data", {}).get("__type") or {}).get("fields", [])]
interesting = [f for f in fields if "Adaptive" in f or "httpRequests" in f
               or "firewall" in f.lower()]
print("=== datasets visible on this zone ===")
for f in sorted(interesting):
    print("   ", f)

# 2. Does the adaptive dimension set include city / ASN / IP?
for tname in ("ZoneHttpRequestsAdaptiveGroupsDimensions",
              "ZoneFirewallEventsAdaptiveGroupsDimensions"):
    q = '{ __type(name: "%s") { fields { name } } }' % tname
    d = post({"query": q})
    t = d.get("data", {}).get("__type")
    if not t:
        print(f"\n{tname}: not present on this plan")
        continue
    names = sorted(f["name"] for f in t["fields"])
    hits = [n for n in names if any(k in n.lower() for k in
            ("city", "asn", "ip", "country", "metro", "latitude", "bot"))]
    print(f"\n=== {tname} geo/IP-ish dimensions ===")
    for n in hits:
        print("   ", n)

# 3. Actually try a 24h city query and report the real error if gated.
print("\n=== live attempt: adaptive groups, city + ASN, last 24h ===")
q = """
query($zid: String!, $since: Time!) {
  viewer { zones(filter: {zoneTag: $zid}) {
    httpRequestsAdaptiveGroups(limit: 50,
        filter: {datetime_geq: $since},
        orderBy: [count_DESC]) {
      count
      dimensions { clientCountryName clientCity clientASNDescription }
    }
  } }
}"""
import datetime as dt
since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)) \
    .strftime("%Y-%m-%dT%H:%M:%SZ")
d = post({"query": q, "variables": {"zid": zid, "since": since}})
if d.get("errors"):
    for e in d["errors"]:
        print("   GATED/ERROR:", e.get("message"))
else:
    rows = d["data"]["viewer"]["zones"][0]["httpRequestsAdaptiveGroups"]
    print(f"   OK -- {len(rows)} rows")
    for r in rows[:15]:
        dm = r["dimensions"]
        print(f"   {r['count']:>7}  {dm.get('clientCountryName')}  "
              f"{dm.get('clientCity')}  {dm.get('clientASNDescription')}")
