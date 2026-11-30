"""Probe what a Cloudflare credential is and what it can read.

Reads the token from a FILE (never argv -- argv is visible in `ps`), tries both
credential styles, and prints only non-secret metadata: status, token name,
permission names, zone names. Never echoes the credential.

Usage:  cf_probe.py <token_file> [email_for_global_key]
"""
import json
import sys
import urllib.error
import urllib.request

API = "https://api.cloudflare.com/client/v4"


def call(path, headers):
    req = urllib.request.Request(API + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, None
    except Exception as e:
        return 0, {"_exc": str(e)}


def errs(body):
    if not body:
        return "no body"
    return "; ".join(f"{e.get('code')}:{e.get('message')}"
                     for e in body.get("errors", [])) or "none"


tok = open(sys.argv[1]).read().strip()
email = sys.argv[2] if len(sys.argv) > 2 else None

styles = [("Bearer token", {"Authorization": f"Bearer {tok}",
                            "Content-Type": "application/json"})]
if email:
    styles.append(("Global API key", {"X-Auth-Email": email,
                                      "X-Auth-Key": tok,
                                      "Content-Type": "application/json"}))

working = None
for label, h in styles:
    st, body = call("/user/tokens/verify", h)
    ok = bool(body and body.get("success"))
    print(f"[{label}] /user/tokens/verify -> HTTP {st} success={ok} ({errs(body)})")
    if ok:
        print("   token status:", (body.get("result") or {}).get("status"))
        working = h
        break

if not working:
    # A Global API Key has no /tokens/verify; prove it another way.
    for label, h in styles:
        st, body = call("/zones?per_page=50", h)
        if body and body.get("success"):
            print(f"[{label}] authenticates via /zones (HTTP {st})")
            working = h
            break

if not working:
    print("\nNo style authenticated. This credential cannot reach the CF API.")
    sys.exit(1)

st, body = call("/zones?per_page=50", working)
print(f"\n/zones -> HTTP {st} ({errs(body)})")
for z in (body or {}).get("result", []) or []:
    print(f"   zone {z.get('name')}  id={z.get('id')[:8]}…  status={z.get('status')}"
          f"  plan={(z.get('plan') or {}).get('name')}")
    perms = z.get("permissions") or []
    if perms:
        print("     permissions:", ", ".join(perms))
