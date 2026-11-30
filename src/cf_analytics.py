"""Cloudflare EDGE analytics for hoki.co.nz -- the numbers GoAccess cannot see.

GoAccess reads the ORIGIN access log, so every edge cache HIT is invisible to
it. This asks Cloudflare instead, via the GraphQL Analytics API, and prints
per-day uniques/requests plus a cached-vs-origin split and a bot split.

Token is read from a FILE, never argv. Only aggregate numbers are printed.

Usage:  cf_analytics.py <token_file> [days]
"""
import datetime as dt
import json
import sys
import urllib.error
import urllib.request

GQL = "https://api.cloudflare.com/client/v4/graphql"
REST = "https://api.cloudflare.com/client/v4"

tok = open(sys.argv[1]).read().strip()
days = int(sys.argv[2]) if len(sys.argv) > 2 else 7
H = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers=H, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def get(path):
    req = urllib.request.Request(REST + path, headers=H)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


zones = get("/zones?name=hoki.co.nz")["result"]
if not zones:
    print("zone hoki.co.nz not visible to this token")
    sys.exit(1)
zid = zones[0]["id"]

# NZDT is UTC+13; CF buckets days in UTC, so a "day" here is a UTC day.
today = dt.datetime.now(dt.timezone.utc).date()
since = (today - dt.timedelta(days=days - 1)).isoformat()
until = today.isoformat()

q = """
query($zid: String!, $since: String!, $until: String!) {
  viewer { zones(filter: {zoneTag: $zid}) {
    httpRequests1dGroups(limit: 30,
        filter: {date_geq: $since, date_leq: $until},
        orderBy: [date_ASC]) {
      dimensions { date }
      uniq { uniques }
      sum { requests pageViews cachedRequests bytes threats
            responseStatusMap { edgeResponseStatus requests }
            clientHTTPVersionMap { clientHTTPProtocol requests }
            countryMap { clientCountryName requests } }
    }
  } }
}"""

d = post(GQL, {"query": q, "variables": {"zid": zid, "since": since, "until": until}})
if d.get("errors"):
    print("GraphQL errors:", json.dumps(d["errors"])[:400])
    sys.exit(2)

rows = d["data"]["viewer"]["zones"][0]["httpRequests1dGroups"]
print(f"=== Cloudflare EDGE, hoki.co.nz, {since}..{until} (UTC days) ===")
print(f"{'date':12} {'uniques':>8} {'requests':>9} {'pageviews':>10} "
      f"{'cached':>8} {'cache%':>7} {'threats':>8}")
tot_u = tot_r = 0
for r in rows:
    s, date = r["sum"], r["dimensions"]["date"]
    u = r["uniq"]["uniques"]
    rq, cs = s["requests"], s["cachedRequests"]
    pct = (cs / rq * 100) if rq else 0
    print(f"{date:12} {u:>8} {rq:>9} {s['pageViews']:>10} "
          f"{cs:>8} {pct:>6.1f}% {s['threats']:>8}")
    tot_u += u
    tot_r += rq
print(f"{'TOTAL':12} {tot_u:>8} {tot_r:>9}   (uniques are per-day, not deduped)")

if rows:
    last = rows[-1]["sum"]
    cm = sorted(last.get("countryMap") or [],
                key=lambda x: -x["requests"])[:8]
    if cm:
        print(f"\n=== countries, {rows[-1]['dimensions']['date']} ===")
        for c in cm:
            print(f"   {c['clientCountryName']:4} {c['requests']:>7}")
    sm = sorted(last.get("responseStatusMap") or [],
                key=lambda x: -x["requests"])[:8]
    if sm:
        print("\n=== status codes, same day ===")
        for c in sm:
            print(f"   {c['edgeResponseStatus']:4} {c['requests']:>7}")
