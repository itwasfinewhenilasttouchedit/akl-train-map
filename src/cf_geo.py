"""Last-24h visitor breakdown for hoki.co.nz: country, network (ASN), client IP.

Cloudflare FREE plan has NO clientCity dimension (httpRequestsAdaptiveGroups
rejects it outright: 'unknown field "clientCity"'). City-level geo needs a paid
plan or Logpush. What IS available on Free: clientCountryName, clientAsn /
clientASNDescription, clientIP, and the bot-score fields -- which together give
a better answer than city anyway, since ASN names the actual network.

Token read from a FILE, never argv. Usage: cf_geo.py <token_file> [hours]
"""
import datetime as dt
import ipaddress
import json
import sys
import urllib.request

GQL = "https://api.cloudflare.com/client/v4/graphql"
REST = "https://api.cloudflare.com/client/v4"
tok = open(sys.argv[1]).read().strip()
hours = int(sys.argv[2]) if len(sys.argv) > 2 else 24
H = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def post(payload):
    req = urllib.request.Request(GQL, data=json.dumps(payload).encode(),
                                 headers=H, method="POST")
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def get(path):
    req = urllib.request.Request(REST + path, headers=H)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


zid = get("/zones?name=hoki.co.nz")["result"][0]["id"]
since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)) \
    .strftime("%Y-%m-%dT%H:%M:%SZ")
NZ = dt.timezone(dt.timedelta(hours=13))
print(f"window: last {hours}h, since {since} "
      f"({dt.datetime.strptime(since, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).astimezone(NZ):%Y-%m-%d %H:%M} NZDT)\n")


def group(dims, limit=200, extra=""):
    q = """
    query($zid: String!, $since: Time!) {
      viewer { zones(filter: {zoneTag: $zid}) {
        httpRequestsAdaptiveGroups(limit: %d,
            filter: {datetime_geq: $since},
            orderBy: [count_DESC]) {
          count
          %s
          dimensions { %s }
        }
      } }
    }""" % (limit, extra, " ".join(dims))
    d = post({"query": q, "variables": {"zid": zid, "since": since}})
    if d.get("errors"):
        print("  ERROR:", "; ".join(e.get("message", "?") for e in d["errors"]))
        return []
    return d["data"]["viewer"]["zones"][0]["httpRequestsAdaptiveGroups"]


print("=== BY COUNTRY ===")
rows = group(["clientCountryName"])
tot = sum(r["count"] for r in rows)
for r in rows[:12]:
    c = r["dimensions"]["clientCountryName"]
    print(f"  {c:4} {r['count']:>7}  {r['count']/tot*100:5.1f}%")
print(f"  {'ALL':4} {tot:>7}")

print("\n=== BY NETWORK (ASN) ===")
rows = group(["clientAsn", "clientASNDescription", "clientCountryName"])
for r in rows[:15]:
    d_ = r["dimensions"]
    print(f"  {r['count']:>7}  AS{d_['clientAsn']:<7} "
          f"{(d_['clientASNDescription'] or '?')[:38]:<38} {d_['clientCountryName']}")

print("\n=== BY CLIENT IP ===")
rows = group(["clientIP", "clientCountryName", "clientASNDescription"])
print(f"  distinct IPs returned: {len(rows)}")
for r in rows[:20]:
    d_ = r["dimensions"]
    ip = d_["clientIP"]
    try:
        v = ipaddress.ip_address(ip).version
    except ValueError:
        v = "?"
    print(f"  {r['count']:>7}  v{v} {ip:<40} {d_['clientCountryName']:3} "
          f"{(d_['clientASNDescription'] or '?')[:30]}")

print("\n=== BOT vs HUMAN (botScore: 1=bot ... 99=human, 0=unscored) ===")
rows = group(["botScoreBucketBy10"])
for r in sorted(rows, key=lambda x: (x["dimensions"]["botScoreBucketBy10"] or 0)):
    b = r["dimensions"]["botScoreBucketBy10"]
    label = "unscored/cached" if b == 0 else f"{b}-{b+9}"
    print(f"  {label:>16}: {r['count']:>7}")
