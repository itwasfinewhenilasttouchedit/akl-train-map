# Unit identity: names, logos, photos, crown, bike train

Status: **design, not built.** Batch 2. Blocked on the batch-1 subagent
finishing, because it holds `server.py`, `archive.py`, `index.html`,
`pixel.css`, `shot_fleet.py` and `test_fleet.py` — every file this touches.

## What changed about the risk

The first framing of this work was *public* photo uploads, which needed
Google accounts, auto-moderation, a takedown path and a Privacy Act read.
The user then scoped it to **admin-only**: "allow *me* to upload photos and
edit the unit info".

That removes the entire risk surface, and the earlier objection is formally
withdrawn:

- **No OAuth, no accounts.** `admin_ok()` already exists at
  `src/server.py:889`: `x-admin-token` header or `?token=`, compared with
  `secrets.compare_digest`. It **fails closed** — unset `ADMIN_TOKEN` shuts
  the routes rather than opening them. `/api/admin/reports` already uses it.
  The token is held in the operator's secret store.
- **No auto-moderation.** A train classifier was only ever a proxy for
  "untrusted uploader". With one trusted uploader it is pure cost. The
  honest control is that the endpoint is shut to everyone else.
- **No personal data.** Nothing about a user is stored, so the site remains
  free of anything worth stealing, which is its current best property.

If uploads are ever opened to the public, **every one of those objections
comes back** and this doc must be revisited. Hash-matching against known-bad
material and a takedown path are the price of public uploads — not the
train check.

## Named units (the Sir Nigel Gresley treatment)

Names are **not** to be invented; the user supplies them. Free-text per
unit, editable later via the admin endpoint.

### The starting list (user-supplied 2026-11-28)

| Set | Name | Why | Provenance |
|----:|------|-----|-----------|
| 958 | **Mallard** | Holds the fleet speed record | LNER A4, world steam record 126 mph, 1938. User's choice, and already the project's house voice. |
| 321 | **Lance Armstrong** | The bike train | User's choice. Flagged once: reads as a doping joke to a stranger on a public page. Admin-editable. |
| 524 | **Josephine** | Hardest-working unit in the archive — **16,661 obs**, the highest of all 95 | Agent's choice. NZ's most famous preserved locomotive: double-ended Fairlie, 1872, Toitū Otago Settlers Museum, Dunedin; worked the steep Dunedin grades. |

Set 524 was picked from data, not taste: it tops the fleet by observation
count (524: 16,661; 932: 16,452; 917: 16,138; 1018: 15,950; 1074: 15,843).
Note 958 itself has only 12,614 obs — the record holder is not the busiest
unit, which is why the crown and the mileage name land on different trains.

**Do not hardcode these three.** They are seed rows in `unit_meta`, inserted
once and editable through the admin endpoint like any other. A name baked
into a template cannot be corrected without a deploy.

Storage: a new table rather than columns on `unit`, so the archive's
hot clustered path is untouched.

```sql
CREATE TABLE IF NOT EXISTS unit_meta(
  set_no   INTEGER PRIMARY KEY,
  name     TEXT,          -- "Sir Nigel Gresley"; NULL = unnamed
  logo     TEXT,          -- relative path or built-in icon id; NULL = none
  note     TEXT,          -- free admin text for the unit page
  updated  TEXT           -- ISO ts, who/when auditing
);
```

`CREATE TABLE IF NOT EXISTS` is safe here because the table is new. Adding a
column to an EXISTING table on the live DB must use `ALTER TABLE ADD COLUMN`
— `CREATE TABLE IF NOT EXISTS` is a silent no-op on the 79.9 MB prod file.
See MEMORY.md on the `archive._migrate()` `want` dict.

## Logos — uploaded image per unit (user decision 2026-11-28)

Not a built-in icon set. One uploaded image per unit, same admin-only path
as the photos, referenced from `unit_meta.logo`.

**Consequence the user should know:** there is no artwork in the repo and
none on the prod host, so "render logos for Mallard / Lance Armstrong /
Josephine" cannot produce pictures until three files are uploaded. What ships
is the *rendering path* plus a graceful empty state — a named unit with no
logo yet shows its name and a neutral placeholder, never a broken image icon
and never a blank gap. The three names render immediately; their logos
appear the moment they are uploaded, with no deploy.

Do **not** ship placeholder artwork invented by the agent and do **not**
fetch images off the web for this: a Mallard photo is somebody's copyright,
and silently embedding one in a public site is a real problem. The
placeholder must be obviously a placeholder (a neutral glyph), not a stand-in
pretending to be the real thing.

Upload handling:

- Admin-only, behind `admin_ok()`.
- Re-encode server-side and cap dimensions; never trust the client's
  content-type or filename.
- Store under a server-chosen name derived from `set_no`, never from the
  uploaded filename — a client-controlled path is a traversal bug waiting to
  happen.
- Accept a small allowlist of raster formats only. Reject SVG: it is script
  capable and this is served from the same origin as the app.
- The prod host has 208 GB free of 222 GB, so capacity is a non-issue, but
  the archive itself grows ~6.2 GB/year and uploads must not be allowed to
  compete with it unbounded. Cap per-unit count and per-file size.

## Crown — computed, never hardcoded

Current record: **112.4 km/h, AMP 958, 2026-11-24 05:57:58**, corroborated
by coupled partner **AMP 1168 at 112.0 km/h the same second**.

The archive grows ~17 MB/day and nothing prunes it, so **this record will be
beaten.** A hardcoded crown silently becomes a lie the day it is. Derive it
from `obs` with:

- `fix_age_s <= 60` (stale fixes attribute speed to the wrong place/time),
- `speed_dkmh / 10` (deci-km/h — never difference consecutive fixes),
- a sanity ceiling: AM-class EMUs are geared for 110 km/h, so treat anything
  materially above **~115 km/h** as suspect, not as a new record,
- the **coupled-partner cross-check** as the validity test: a genuine record
  shows the other half of the set within ~1 km/h at the same timestamp. One
  unit alone at an outlier speed is GPS noise.

Cache it with the existing fleet TTL; it cannot change faster than the
archive is written.

## Bike train

Target is **set 321**. Live `/api/fleet` shows it as `AM 321`, labels
`["321", "AMP 321"]` — the "AMT321" in `src/seed_feedback.py:43` is a
user-typed *car* label (`AMT` is the trailer car of the set), not a separate
unit.

**Caveat to confirm with the user before this ships:** the only evidence
that 321 is the bike train is a single user report —
`"not a smell — this is the bike train!"` (`seed_feedback.py:43`, with the
explanatory comment at `web/index.html:2076`). That is one person's claim,
not an AT roster fact. A permanent badge on a guess is exactly the kind of
false precision this project avoids. Either confirm it or render the badge
from `unit_meta` so it can be corrected without a deploy.

Treatment: distinct icon + badge in both the fleet list and the unit page.
Must not be colour-only or glyph-only — needs an `aria-label`/`title`, same
rule as the warning/tick glyph in batch 1.

## Photos

Admin-only upload, one or more per unit. Store on disk under the app dir and
reference by path from `unit_meta` / a `unit_photo` table; the prod host has
208 GB free of 222 GB, so capacity is a non-issue, but the archive itself
grows 6.2 GB/year and photos should not be allowed to compete with it
unbounded. Cap dimensions and re-encode on upload rather than trusting the
client, and never serve an uploaded file from a path the uploader controls.

## Open questions for the user

1. The starting list of unit names (user said they'd supply it).
2. Logo: uploaded image per unit, built-in icon set, or built-in now and
   custom upload later.
3. Bike-train badge: list + unit page, or unit page only.
4. Whether set 321 as "the bike train" is actually correct.
