"""Last-24h visitor breakdown for hoki.co.nz from the Cloudflare EDGE.

FREE-PLAN REALITY (probed with cf_dims.py, do not re-guess):
  OK    : clientIP, clientCountryName, clientRequestPath, clientRequestHTTPHost,
          clientDeviceType, userAgentBrowser, edgeResponseStatus, cacheStatus
  GATED : clientAsn, clientASNDescription, botScore*, clientRefererHost
  ABSENT: clientCity (field does not exist at all -> no city-level geo)
A single gated dimension fails the WHOLE query, so never batch a gated field
with a good one.

ASN/org enrichment is therefore done locally from the IP, not by Cloudflare.

Token read from a FILE, never argv. Usage: cf_visitors.py <token_file> [hours]
"""
import datetime as dt
import ipaddress
import json
import subprocess
import sys
import urllib.request

GQL = "https://api.cloudflare.com/client/v4/graphql"
REST = "https://api.cloudflare.com/client/v4"
tok = open(sys.argv[1]).read().strip()
hours = int(sys.argv[2]) if len(sys.argv) > 2 else 24
H = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
NZ = dt.timezone(dt.timedelta(hours=13))


def post(p):
    r = urllib.request.Request(GQL, data=json.dumps(p).encode(), headers=H,
                               method="POST")
    with urllib.request.urlopen(r, timeout=40) as x:
        return json.loads(x.read())


def get(p):
    r = urllib.request.Request(REST + p, headers=H)
    with urllib.request.urlopen(r, timeout=20) as x:
        return json.loads(x.read())


zid = get("/zones?name=hoki.co.nz")["result"][0]["id"]
start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
print(f"=== hoki.co.nz, last {hours}h "
      f"(since {start.astimezone(NZ):%a %d %b %H:%M} NZDT) ===\n")


def group(dims, limit=500):
    q = """
    query($zid: String!, $since: Time!) {
      viewer { zones(filter: {zoneTag: $zid}) {
        httpRequestsAdaptiveGroups(limit: %d, filter: {datetime_geq: $since},
            orderBy: [count_DESC]) { count dimensions { %s } }
      } }
    }""" % (limit, " ".join(dims))
    d = post({"query": q, "variables": {"zid": zid, "since": since}})
    if d.get("errors"):
        print("  ERROR:", "; ".join(e.get("message", "?") for e in d["errors"]))
        return []
    return d["data"]["viewer"]["zones"][0]["httpRequestsAdaptiveGroups"]


def whois_org(ip):
    """Local enrichment -- CF won't give ASN on Free. Best-effort, offline-safe."""
    try:
        out = subprocess.run(["whois", ip], capture_output=True, text=True,
                             timeout=12).stdout
    except Exception:
        return "?"
    org = netname = None
    for line in out.splitlines():
        low = line.lower()
        if not netname and low.startswith(("netname:",)):
            netname = line.split(":", 1)[1].strip()
        if not org and low.startswith(("org-name:", "orgname:", "descr:",
                                       "organisation:", "organization:")):
            org = line.split(":", 1)[1].strip()
    return (org or netname or "?")[:34]


rows = group(["clientIP", "clientCountryName"])
total = sum(r["count"] for r in rows)
print(f"distinct client IPs: {len(rows)}   total requests: {total}\n")

print("=== TOP CLIENT IPs (enriched locally via whois) ===")
print(f"{'requests':>8} {'%':>6}  {'ver':>3} {'ip':<40} {'cc':<3} network")
for r in rows[:20]:
    ip = r["dimensions"]["clientIP"]
    cc = r["dimensions"]["clientCountryName"]
    try:
        ver = f"v{ipaddress.ip_address(ip).version}"
    except ValueError:
        ver = "?"
    print(f"{r['count']:>8} {r['count']/total*100:5.1f}%  {ver:>3} {ip:<40} "
          f"{cc:<3} {whois_org(ip)}")

print("\n=== IP VERSION SPLIT ===")
agg = {}
for r in rows:
    try:
        v = f"IPv{ipaddress.ip_address(r['dimensions']['clientIP']).version}"
    except ValueError:
        v = "unknown"
    a = agg.setdefault(v, [0, 0])
    a[0] += r["count"]
    a[1] += 1
for v, (c, n) in sorted(agg.items()):
    print(f"  {v:8} {c:>7} requests  {n:>4} distinct IPs  {c/total*100:5.1f}%")

print("\n=== COUNTRY ===")
cagg = {}
for r in rows:
    cc = r["dimensions"]["clientCountryName"]
    a = cagg.setdefault(cc, [0, 0])
    a[0] += r["count"]
    a[1] += 1
for cc, (c, n) in sorted(cagg.items(), key=lambda x: -x[1][0])[:12]:
    print(f"  {cc:4} {c:>7} requests  {n:>4} IPs  {c/total*100:5.1f}%")

print("\n=== DEVICE TYPE ===")
for r in group(["clientDeviceType"], 20):
    print(f"  {str(r['dimensions']['clientDeviceType']):10} {r['count']:>7}")

print("\n=== BROWSER / UA ===")
for r in group(["userAgentBrowser"], 30)[:12]:
    print(f"  {str(r['dimensions']['userAgentBrowser']):22} {r['count']:>7}")
