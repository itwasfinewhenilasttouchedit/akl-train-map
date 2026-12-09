# Auckland Live Train & Ferry Map

A self-hosted website showing every Auckland train moving on a map in real
time — real GPS positions, headings, occupancy, live delays and **unit numbers**
(AMP 973) — with an automatic keyless fallback if no API key is configured.
Auckland ferries are on the map too (terminals, sailings and live vessels where
AT reports them), and every train line and ferry route has a crawlable
scheduled timetable page (`/timetables`), baked from AT's GTFS at build time.

![screenshot](output/map.png)

## Run it

```bash
./run.sh                 # http://localhost:8731
PORT=9000 ./run.sh       # different port
```

First run downloads AT's GTFS feed (~32 MB) and builds the rail geometry.
Thereafter it starts in a second; geometry auto-rebuilds weekly.

## Fleet accounts and verified rides

Fleet progress is stored per account after an explicit browser GPS verification,
not by manual marking. The browser collects at least 30 seconds of samples; the
server requires a fresh live unit position, <=75 m co-location, <=50 m reported
accuracy, movement >=2 m/s, speed within max(3 m/s, 25%), heading within 25
degrees, and sample gaps <=10 seconds. GPS is proximity evidence and can be
spoofed; raw coordinates are discarded after the decision.

Magic-link email delivery requires deployment-only `FLEET_SMTP_HOST`,
`FLEET_SMTP_PORT`, `FLEET_SMTP_TLS_MODE`, `FLEET_SMTP_FROM`,
`FLEET_SMTP_USER`, and `FLEET_SMTP_PASSWORD`. `FLEET_SMTP_TLS_MODE` must be
explicitly `starttls` for a generic SMTP server that supports STARTTLS, or
`implicit_tls` for an SMTP server whose TLS starts on connect. The mode is never
inferred from the hostname or port. Set `FLEET_OWNER_EMAIL` out of Git to
authorize the reserved `@TheHoki` username. The public Fleet leaderboard
exposes only canonical usernames and verified distinct-set counts, plus the
signed-in user's rank.

### Cloudflare Email Service SMTP

Cloudflare Email Service SMTP uses these nonsecret connection settings:

```text
FLEET_SMTP_HOST=smtp.mx.cloudflare.net
FLEET_SMTP_PORT=465
FLEET_SMTP_TLS_MODE=implicit_tls
FLEET_SMTP_USER=api_token
```

It does **not** support STARTTLS. The password is a scoped Cloudflare API token;
provide it to the deployment only as `FLEET_SMTP_PASSWORD` (never commit or
print its value).

Before deploying, in the Cloudflare dashboard:

1. In the Cloudflare dashboard, open **Email → Email Sending**, onboard the
   sending domain, and publish/verify the DNS records Cloudflare gives you.
   Use an address on that onboarded domain for `FLEET_SMTP_FROM`.
2. Open **My Profile → API Tokens → Create Token**. Create a custom token with
   the account permission **Email Sending: Edit**, scoped to the intended
   account; do not use a global API key or an unrelated zone-edit token.
3. Store the resulting token as the deployment secret variable
   `FLEET_SMTP_PASSWORD`, and set the four nonsecret settings above. Send a
   test magic link through the application; do not test by enabling STARTTLS.

The token is the only secret in this configuration; this repository does not
create, store, or configure it.

Links carry the one-time token in the URL fragment (`/#auth-token=...`), never
in a GET query. The browser removes the fragment and redeems it with a no-store
POST; tokens remain single-use and expire after `FLEET_MAGIC_LINK_TTL`.
Authentication requests return the same generic response for valid and unknown
accounts. Persistent SQLite limits apply to link requests, redemption attempts,
and ride submissions. A forwarded client IP is used only when the peer is in
`FLEET_TRUSTED_PROXY_CIDRS` AND `FLEET_CLIENT_IP_HEADER` names the one header
that proxy sets (e.g. `cf-connecting-ip`); there is no X-Forwarded-For or
Fly-Client-IP fallback, and a trusted request without that header shares one
"unattributed" bucket. Leave both unset until the ingress checks in
`docs/agent_access.md` pass.

## Agent API and MCP (off by default)

Read-only access for AI agents: onboarding by emailed one-time code, a default
read-only API key, a JSON API under `/api/agent/v1/`, and an MCP server at
`/api/agent/mcp`. Agent-facing docs are served at `/llms.txt`
(`web/llms.txt`); a companion skill is in `skills/hoki/SKILL.md`. It uses the
same SMTP settings as Fleet and adds no poller (departures/alerts cache
misses fetch from AT through the same shared caches as the map). `AGENT_ACCESS=on` enables
it; unset means off. See `docs/agent_access.md` for the AT terms evidence,
limits, proxy settings and the launch checklist.

## What it shows


- Every live train at its **actual GPS position**, rotated to its real heading.
- The **unit number** of each train (AMP 973), in the list and in the popup.
- Live delay against the timetable, and carriage occupancy.
- **The whole fleet, not just trains in service.** Filled arrows are passenger
  services. Hollow squares are units with no trip — stabled stock, empty-stock
  moves and depot shunts — shown with their location and whether they're moving,
  but no destination or ETA, because AT gives them none. Toggle them off in the
  legend ("Not in service").
- **Rider feedback per unit.** Click any train → "Report this train": category,
  severity, notes, optional AT case reference. Reported units get a coloured
  badge on the map and in the list, and the panel shows the most-reported units.
  Reports are keyed on the set number, so AMT701 and AMP 701 are one train.
- Line colours and filters: Eastern/Western, Southern/Onehunga loop, Onehunga, Huia.
- All 102 rail stations with name tooltips.
- A next-arrivals list, sorted by ETA; click a row to fly to that train.
- **Station departure boards.** Tap a station for the next eight departures
  (live from AT where available, timetable otherwise, and it says which). Tap a
  departure for the service: platform, destination, the unit when AT has named
  one, that unit's open reports, and any service alert in force for the line or
  station. Reporting is a button there, not what a tap means.
- Per-train popup: destination, from → to, ETA, platform, delay, speed,
  percentage of the way between stops.

## Two data paths

**With an API key** (free from https://dev-portal.at.govt.nz) it reads AT's
GTFS-Realtime feeds: one request returns every vehicle in Auckland with GPS,
bearing, speed, occupancy and unit number. A second request gives live delays.
The GTFS schedule, prepared at build time, turns a position into "next stop and
when" without any further polling.

**Without a key** it falls back to `src/live_infer.py`, which needs no signup at
all: AT's own Journey Planner ships a public key that opens the per-station
departures endpoint. Poll all 102 rail stations concurrently (~0.6 s), group by
journey, and interpolate each train along the real GTFS track polyline between
its last and next station. No unit numbers, and positions are time-interpolated
rather than GPS, but the map works.

The page says which one is live.

### Supplying the key

Either set `AT_API_KEY`, or — better — keep the key out of the deployment
entirely by pointing the app at a secret store:

```
CR_SECRET_URL=https://your-secret-store.example/secrets/AT_API_KEY
CR_SECRET_TOKEN=<scoped, revocable token>
```

The store just has to answer `GET $CR_SECRET_URL` with the bare key as the body
and honour `Authorization: Bearer $CR_SECRET_TOKEN`. Any secret manager will do.

The key is fetched at startup and cached for 15 minutes, so rotating it needs no
redeploy.

## Layout

```
run.sh                  start everything
src/build_static.py     GTFS zip -> rail geometry, stop projections, hop times
src/live.py             live poller + position inference (runnable standalone)
src/server.py           FastAPI: /, /api/trains, /api/health
src/shot.py             Playwright screenshot, used for verification
web/index.html          Leaflet front end
web/rail_geo.json       slim geometry for the browser (178 KB)
output/rail_geo.json    full geometry for the server (11 MB)
```

## API

- `GET /api/trains` — live train list + poll stats
- `GET /api/health` — `{ok, trains, stops_polled, poll_ms, last_fetch}`

## Caveats

- The departures key is AT's own public web key. If AT rotates it, pull the new
  one from their Journey Planner bundle, or register a free key at
  https://dev-portal.at.govt.nz and use the proper realtime feed instead.
- Only *monitored* journeys appear — a train with no live predictions is omitted.
- "Huia" is the Pukekohe shuttle; often 0 running outside peak.