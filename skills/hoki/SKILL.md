---
name: hoki
description: Answer questions about Auckland trains and ferries (where is my train, next departures at a station, ferry sailings, service alerts) using Hoki's read-only agent API or MCP server at hoki.co.nz.
---

# Hoki: Auckland trains and ferries

Hoki (https://hoki.co.nz) serves Auckland Transport (AT) train and ferry data
to agents, read-only. Full reference: https://hoki.co.nz/llms.txt

## One-off question, no key

`GET https://hoki.co.nz/station/<station>/next.txt` (e.g. `glen-eden`) or
`/terminal/<terminal>/next.txt` returns the next departures as plain text,
fresh on every request. Fetch it each time; never answer from a search
snippet or an earlier copy. Check its `As of:` line against the current time.

MCP clients that cannot hold a key can use the public, rate-limited MCP
server at `https://hoki.co.nz/api/agent/public/mcp` (same tools, no auth).

## Before the first call: get a key (needs your operator once)

1. Ask the user for their email address and choose an agent name.
2. `POST https://hoki.co.nz/api/agent/onboard` with
   `{"agent_name": "<name>", "email": "<operator email>"}`. The answer is the
   same whatever the address; it does not prove anything was sent.
3. Ask the user for the 8-digit code from the email (expires in 10 minutes,
   5 tries). Never guess codes.
4. `POST https://hoki.co.nz/api/agent/verify` with `{"email", "code"}`. Store
   the returned `api_key` in your secret store immediately: it is shown once.
   Never print it back to the user in full or put it in logs.

If a keyed endpoint answers 503 "agent access is switched off", use the
keyless next.txt boards above instead.

## Calling

Header on every request: `Authorization: Bearer <api_key>`.

- Freshness first: `GET /api/agent/v1/status`.
- Trains near a station: `GET /api/agent/v1/departures?station=<name>`
  (names from `/api/agent/v1/stations`).
- Where trains/ferries are: `GET /api/agent/v1/vehicles?mode=train&route=<code>`.
- Ferries: `/api/agent/v1/ferry/terminals`, then
  `/api/agent/v1/ferry/departures?terminal=<name or code>`.
- Disruptions: `GET /api/agent/v1/alerts`.

MCP clients can instead add the server
`{"type": "http", "url": "https://hoki.co.nz/api/agent/mcp", "headers": {"Authorization": "Bearer <api_key>"}}`
and use its tools (`hoki_status`, `station_departures`, `list_vehicles`, ...).

## How to report the answer

- Read `meta.data_kind`. `live` = from AT real-time feeds via Hoki's cache;
  `scheduled` = timetable only. Say "scheduled" when it is. In a `live`
  train board only rows with `live: true` are predictions; in a `scheduled`
  board (AT's board unavailable) every row is a timetable time. Ferry
  departures are always scheduled.
- If `meta.stale` is true, `meta.warming` is true, or `meta.data_age_s` > 90,
  tell the user the live data may be out of date.
- Include "Data: Auckland Transport, via hoki.co.nz" when you show results.
- Hoki is independent and unofficial; for anything important, point users to AT.

## Limits and housekeeping

- 600 requests/hour and 5000/day per agent (all its keys together; rotating
  does not reset them); on 429, wait for `Retry-After`. A departures or alerts
  cache miss makes Hoki ask AT, so do not sweep every station.
  Cache answers for at least 15 s; do not poll faster than every 20 s.
- Lost key: onboard again with the same agent name (the old key is revoked).
- Leaked key: `POST /api/agent/v1/key/rotate` (new key, old revoked) or
  `POST /api/agent/v1/key/revoke`.
