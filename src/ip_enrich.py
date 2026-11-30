"""Enrich a list of IPs with network owner + whatever city the registry publishes.

Cloudflare's Free plan has no clientCity and gates clientAsn, so geography and
ASN must come from somewhere else. This uses RDAP over plain HTTPS (no `whois`
binary on this box, no pip install): rdap.org redirects to the authoritative
RIR, and APNIC/ARIN/RIPE return the netname, the holder org and sometimes a
city in the address/vcard fields.

CAVEAT worth stating in any report: RDAP city = where the ISP REGISTERED the
range (often a head office), NOT where the user is. For 2-degree ISPs like
Spark/Vodafone NZ this is usually the wrong city for the actual person.

Usage: ip_enrich.py <file-with-one-ip-per-line>
"""
import json
import re
import sys
import urllib.error
import urllib.request

UA = {"User-Agent": "hoki-traffic-report/1.0", "Accept": "application/rdap+json"}


def rdap(ip):
    try:
        req = urllib.request.Request(f"https://rdap.org/ip/{ip}", headers=UA)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except Exception:
        return None


def pick(d):
    if not d:
        return {}
    out = {"netname": d.get("name"), "handle": d.get("handle"),
           "range": f"{d.get('startAddress','?')}-{d.get('endAddress','?')}",
           "country": d.get("country")}
    orgs, cities = [], []
    for ent in d.get("entities") or []:
        roles = ent.get("roles") or []
        v = ent.get("vcardArray")
        name = None
        if v and len(v) > 1:
            for f in v[1]:
                if f[0] == "fn":
                    name = f[3]
                if f[0] == "adr":
                    val = f[3]
                    if isinstance(val, list):
                        parts = [p for p in val if p]
                        if len(parts) >= 3:
                            cities.append(parts[2] if parts[2] else parts[1])
                    elif isinstance(val, str):
                        cities.append(val.replace("\n", ", "))
        if name and ("registrant" in roles or "administrative" in roles
                     or "technical" in roles or not roles):
            orgs.append(name)
    for rem in d.get("remarks") or []:
        for line in rem.get("description") or []:
            m = re.search(r"\b(Auckland|Wellington|Christchurch|Hamilton|"
                          r"Dunedin|Tauranga)\b", line, re.I)
            if m:
                cities.append(m.group(1))
    out["org"] = orgs[0] if orgs else None
    out["city_hint"] = next((c for c in cities if c), None)
    return out


ips = [l.strip() for l in open(sys.argv[1]) if l.strip()]
print(f"{'ip':<42} {'cc':<3} {'netname':<22} {'org':<30} city-hint(registry)")
for ip in ips:
    d = pick(rdap(ip))
    print(f"{ip:<42} {str(d.get('country') or '?'):<3} "
          f"{str(d.get('netname') or '?')[:22]:<22} "
          f"{str(d.get('org') or '?')[:30]:<30} {d.get('city_hint') or '-'}")
