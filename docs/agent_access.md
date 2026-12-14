# Agent access: design, terms evidence, launch checklist

Code: `src/agent_access.py` (codes, keys, usage, retention), `src/agent_api.py`
(routes, read-only API, MCP). Agent docs: `web/llms.txt` (served at
`/llms.txt`). Companion skill: `skills/hoki/SKILL.md`.

## Switch

`AGENT_ACCESS=on` opens onboarding, the keyed API and MCP. **Any other value,
or unset, means off** (503 on every agent route; `/llms.txt` still served).
It must stay off in production until the terms question below is resolved
AND production launch is explicitly authorised.

## AT terms: what was checked (2026-12-10) and what is unresolved

| Source | What it says | Evidence |
|---|---|---|
| https://at.govt.nz/about-us/at-data-sources | "Our open data ... is licensed under a Creative Commons licence: This work is licensed under a Creative Commons Attribution 4.0 International License." Next section, "APIs": the developer portal "is provided to developers and companies under the Auckland Transport API conditions terms and conditions"; "The API data includes: Real-time alerts, vehicle locations and trip updates. ..." | fetched by curl, 200 |
| https://dev-portal.at.govt.nz/api-terms-of-use | Visible page: only "Agreement to terms ... These terms apply to the entire contents of the Site and to any web feeds produced by the Site." The body sits in an HTML widget, `/content/html_widgets/vqenb.html` (sha256 `1372bd89...30fd9f` on 2026-12-10), rendered in a ~5 px iframe. It is a data.govt.nz-style template. CC BY 3.0 NZ applies to "copyright material on the Site itself. It does not apply to the actual datasets themselves", and "The licences that apply to the datasets themselves (if any) are selected by the source agencies ... AT is not able to grant any licence for a dataset whose licence is not stated on this Site." | curl + Playwright render |
| https://at.govt.nz/about-us/about-this-site/terms-conditions/copyright-statement | Website content may be reproduced if accurate, not misleading, and the source and copyright status are acknowledged. This covers website content, not API data. | curl, 200 |

Conclusion:
- GTFS/static open data is CC BY 4.0. Attribution is required, and it is given in every `meta`.
- None of the pages found prohibits redistributing real-time API data. None of them explicitly grants it either:
  - The CC BY 4.0 sentence appears in the "open data" paragraph, before the "APIs" heading.
  - The API terms defer dataset licensing to the source agency, which is AT itself.
  - Any per-product terms shown at developer-portal sign-up were not visible without an account and were not checked.
- **Unresolved.** It needs written confirmation from AT (developer portal contact / open data team). The confirmation should state that real-time data obtained via the API may be re-served to third-party API/MCP consumers, with attribution.
- The public map already shows this data. That does not establish rights for a keyed API. Approval from the site owner alone does not establish AT licence rights.

## Proxy topology and rate limits (verified 2026-12-10)

Production: cloudflared connects to `localhost:8731`, and docker-proxy forwards that to the container. Every public request therefore arrives from peer **172.18.0.1**. This was checked by sampling the container's `/proc/net/tcp` during 60 requests to https://hoki.co.nz: 60/60 had peer `172.18.0.1`.

`FLEET_TRUSTED_PROXY_CIDRS` is unset in prod, so all clients share ONE per-IP bucket. With the agent limits that means:
- 5 onboardings an hour site-wide.
- One abuser can exhaust that bucket for everyone (denial of service, but no data exposure).

### Client identity fails closed (revised after review t_3be5eb69)

`client_ip()` honours a forwarded address only when BOTH settings are present:

| Setting | Meaning |
|---|---|
| `FLEET_TRUSTED_PROXY_CIDRS` | exact peer address(es) of the proxy as seen by the app socket |
| `FLEET_CLIENT_IP_HEADER` | the ONE header that proxy sets authoritatively (Cloudflare: `cf-connecting-ip`) |

- Trusted peer, header present once and a valid IP: that IP.
- Trusted peer, header missing / invalid / repeated: the shared `unattributed-via-proxy` bucket. There is NO fallback to `Fly-Client-IP` or `X-Forwarded-For` (a client can forge the first XFF entry through Cloudflare).
- CIDRs set but no header configured: forwarded identity is ignored (peer address used), with a one-time warning.
- Untrusted peer: every forwarding header is ignored.

**Do not simply set `FLEET_TRUSTED_PROXY_CIDRS=172.18.0.1/32`.** 172.18.0.1 is the Docker bridge gateway. It is not proof of Cloudflare ingress: `compose.selfhosted.yaml` publishes `8731` on all interfaces, and with docker-proxy any host-local process (and possibly other Docker paths) also arrives from the gateway and could set `CF-Connecting-IP` itself. Enabling forwarded identity therefore requires, in order:
1. An isolated ingress: publish the app port on loopback only (or a dedicated network that only `cloudflared` can reach), so the only thing connecting from the trusted peer is the tunnel. Record the compose/network change and get it reviewed; it changes prod. *Done in `compose.selfhosted.yaml` (`"127.0.0.1:8731:8080"`). Before that change the trusted peer 172.18.0.1 was also reached from IPv6 link-local neighbours (docker-proxy on `[::]`) and from other containers via the gateway; re-run step 2 after any change to ports or networks. Host-local processes on the production host still map to 172.18.0.1 and are inside the trust boundary, like cloudflared itself.*
2. Verify on the production host, from the container's view (`/proc/net/tcp` or a temporary peer log), the peer address for: tunnel traffic; a client on the local network hitting `<host>:8731`; a host-local `curl`; another container on the same and on the default bridge; and Uvicorn's own `--proxy-headers`/`FORWARDED_ALLOW_IPS` behaviour (`src/server.py` runs Uvicorn directly; its default trusts XFF only from 127.0.0.1, which must stay outside the trusted set). Only the tunnel may map to the trusted CIDR.
3. Then set both `FLEET_TRUSTED_PROXY_CIDRS` (that exact peer) and `FLEET_CLIENT_IP_HEADER=cf-connecting-ip`, and confirm that a forged `CF-Connecting-IP` from a non-tunnel path is ignored.
Until then the shared bucket stays: degraded fairness, not spoofable identity.

Limits (env-overridable, `AGENT_*`):

| Limit | Value |
|---|---|
| Onboarding per client | 5/h |
| Onboarding per email | 3/h, 6/day (silently, same 202 answer) |
| Onboarding global | 30/h, 200/day |
| Verify per client | 20/h |
| Code attempts | 5 per code |
| Bad keys per client | 60/h |
| Per agent account (all its keys; rotation/reissue does not reset) | 600/h, 5000/day |
| Rotations per agent account | 10/day |

Rate buckets share one table but each row stores its own expiry, so an hourly check never prunes a still-current daily bucket (the reviewed head did; daily caps were unreliable). Expired buckets are also purged on a timer.

## Security properties

- **Codes:** 8 digits from `secrets`, stored as HMAC-SHA256 with a per-code salt. 10 min TTL. Single use (deleted before the key is issued). 5 attempts. If the email fails to send, only THAT issued challenge is dropped (matched on its digest), so an older failed send cannot delete a newer delivered code. The unknown/expired path does the same digest, constant-time compare and one write as the wrong-code path; any residual timing difference is bounded by the 20/h per-client verify cap.
- **Anti-enumeration:** onboarding always answers the same 202 for valid input. Verification failures are always `invalid_or_expired`. The one exception is `agent_limit`, and only a holder of a valid code can reach it.
- **Keys:** `hoki_` + 32 random bytes (urlsafe). Shown once. Stored as SHA-256 plus a display prefix. Scope `read`. Rotate, self-revoke and admin revoke are supported. Re-verifying an agent reissues its key and revokes the old one.
- **Logging:** nothing logs codes, keys or emails. Mail failures (agent codes AND Fleet magic links) log a failure class only, e.g. `magic-link delivery failed: tls-certificate-verification (SSLCertVerificationError)`, never the exception text (SMTP errors can embed the recipient) or a traceback. `/api/agent/*` is `no-store`.
- **Fleet TLS failures are visible:** `ssl.SSLCertVerificationError` is a `ValueError`; the reviewed head swallowed it as "invalid address" with no log. Validation and delivery are now separate, so the client still gets the generic 200 and the operator gets the class-only line. Before any merge that deploys, confirm the production host's runtime CA bundle and SMTP hostname verify (not yet tested there).
- **MCP/REST request bounds:** the key is looked up and the per-account limits charged BEFORE any body is read. Bodies are read incrementally and abandoned past 8 KB with or without Content-Length (REST onboarding too). Every MCP POST checks Content-Type, Accept (quality-aware: the most specific matching range must give `application/json` q > 0) and MCP-Protocol-Version; `initialize` must have a string `protocolVersion`, object `capabilities` and `clientInfo` with string `name`/`version` before any version is negotiated; every decoded JSON string (MCP and REST onboarding/verify bodies) must be valid Unicode, else a controlled -32700/400 before anything is echoed, hashed or stored; ids must be string/integer; params/arguments must be objects; tool names must be strings; arguments are validated against the advertised `inputSchema` (string maxLength 80, integer ranges, no extra properties).
- **SMTP:** the TLS certificate is now verified (`ssl.create_default_context()`). Before this, smtplib's default context did not verify it. This also applies to Fleet magic links.
- **Data isolation:** agent responses are whitelisted per field. The agent departure board (`server._departure_board(rider_risk=False)`) never calls `feedback.summary`, so rider reports and report-based risk are not even computed for agents; only AT's unit assignment is attached. Accounts, rides and leaderboards are never read.
- **Upstream reads (not cache-only):** no new feed poller. Agents read `STATE` (20 s poller), the baked GTFS, and two caches shared with the public map: the AT station departure board (15 s) and service alerts (300 s). On a miss those helpers fetch from AT exactly as for a map visitor, so agent traffic can cause upstream board/alert requests (bounded by the per-account limits). Vehicles, stations, terminals and ferry departures never fetch upstream.
- **Scheduled vs live:** vehicles = live (positions may be interpolated, see `meta.positions`); rail departures = `live` when AT's board answered (per row `live` true = AT is tracking a vehicle and the time is AT's expected time; false = the time is AT's scheduled time, including when AT sent an expected time for an untracked service or flagged a service monitored without an expected time; see `board.to_departures`) and `scheduled` for the whole board when it fell back to GTFS (every row `live: false`); ferry departures = always `scheduled` (`vessel_tracked_live` only means a vessel is reporting on that trip); alerts = live. The unit tests cover the labelling with synthetic fixtures constructed to exercise each case; they are not observations from AT's live feed, and how often each case occurs in AT's feed has not been measured.
- **Retention:** a timer started with the app (every `AGENT_PURGE_INTERVAL`, default 300 s, whether or not `AGENT_ACCESS` is on) purges expired codes, usage over 90 days, revoked keys after 30 days, empty accounts, and expired rate buckets. It no longer depends on someone onboarding.

## Launch checklist (none of these is done; public launch is ON HOLD)

1. Written confirmation from AT that real-time API data may be re-served to third-party API/MCP consumers with attribution.
2. Explicit production authorisation from the site owner.
3. Proxy ingress isolated and verified as above, then both proxy settings set.
4. Production runtime SMTP TLS verified (CA bundle + hostname) without sending real mail to third parties.
5. Independent review and exact-head gate of the head being shipped; `AGENT_ACCESS` stays unset/off until 1-4 are done.
