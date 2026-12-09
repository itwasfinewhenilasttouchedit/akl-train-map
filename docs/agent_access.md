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

Production (S21): cloudflared connects to `localhost:8731`, and docker-proxy forwards that to the container. Every public request therefore arrives from peer **172.18.0.1**. This was checked by sampling the container's `/proc/net/tcp` during 60 requests to https://hoki.co.nz: 60/60 had peer `172.18.0.1`.

`FLEET_TRUSTED_PROXY_CIDRS` is unset in prod, so all clients share ONE per-IP bucket. With the agent limits that means:
- 5 onboardings an hour site-wide.
- One abuser can exhaust that bucket for everyone (denial of service, but no data exposure).

`client_ip()` now prefers `CF-Connecting-IP` from a trusted peer. Cloudflare overwrites that header. The first `X-Forwarded-For` entry is spoofable through Cloudflare.

**Launch prerequisite:** set `FLEET_TRUSTED_PROXY_CIDRS=172.18.0.1/32`. Port 8731 is also bound on `0.0.0.0`. LAN clients reach it via DNAT with their own source IP, so they are not trusted. Local processes on S21 are trusted.

Limits (env-overridable, `AGENT_*`):

| Limit | Value |
|---|---|
| Onboarding per client | 5/h |
| Onboarding per email | 3/h, 6/day (silently, same 202 answer) |
| Onboarding global | 30/h, 200/day |
| Verify per client | 20/h |
| Code attempts | 5 per code |
| Bad keys per client | 60/h |
| Per key | 600/h, 5000/day |
| Rotations | 10/day |

## Security properties

- **Codes:** 8 digits from `secrets`, stored as HMAC-SHA256 with a per-code salt. 10 min TTL. Single use (deleted before the key is issued). 5 attempts. Dropped if the email fails to send.
- **Anti-enumeration:** onboarding always answers the same 202 for valid input. Verification failures are always `invalid_or_expired`. The one exception is `agent_limit`, and only a holder of a valid code can reach it.
- **Keys:** `hoki_` + 32 random bytes (urlsafe). Shown once. Stored as SHA-256 plus a display prefix. Scope `read`. Rotate, self-revoke and admin revoke are supported. Re-verifying an agent reissues its key and revokes the old one.
- **Logging:** nothing logs codes, keys or emails. Failures log the exception type only. `/api/agent/*` is `no-store`.
- **SMTP:** the TLS certificate is now verified (`ssl.create_default_context()`). Before this, smtplib's default context did not verify it. This also applies to Fleet magic links.
- **Data isolation:** agent responses are whitelisted per field. Rider reports, risk, accounts, rides and leaderboards are never read.
- **Polling:** no new feed poller. Agents read the same `STATE`, the 15 s departures cache, the 300 s alerts cache and the baked GTFS.
- **Retention:** pending codes ≤10 min; usage 90 days; revoked keys 30 days; empty accounts are forgotten.
