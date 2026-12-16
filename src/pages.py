"""Server-rendered, crawlable pages for stations and lines.

WHY THIS EXISTS
---------------
The whole site is one URL (`/`). Google can index exactly one page, and
nobody can send a friend a link to "Britomart" or "the Southern Line" — the
map is a single JS application and a crawler sees an empty shell.

WHAT GETS A PAGE, AND WHAT DELIBERATELY DOES NOT
------------------------------------------------
Stations (`/station/britomart`) and lines (`/line/southern`). NOT units
(`/train/am-701`), which the backlog note originally proposed.

A unit page is a page about an AM-class set — exactly the metadata a rider
does not think in. ("People just want to know what carriage on the service to
avoid … to them its just a train.") Riders search for the place they are
standing and the line they are on. If an enthusiast-facing unit tier is ever
wanted it can be added later as its own thing; it should not be the first
crawlable surface this site grows.

HONESTY RULES BAKED IN
----------------------
1. **Rendered HTML must say what the map says.** A page that reads "clean"
   while the live map warns is worse than no page. Both read `feedback.summary()`
   and the same consist pairing, and both speak in CARRIAGES, not set numbers
   (see makeupHtml() in web/index.html).
2. **Open reports only. No free text, ever.** Notes are rider-written and may
   name people; the ticker already hides them and a crawlable page is the
   worst possible place to start publishing them. Counts, category and
   carriage only.
3. **Departure times are explicitly labelled.** Station pages render a short
   server-side next-departures snapshot from AT's live board, with a scheduled
   timetable fallback when the board is unavailable. The page cache is short,
   and the label prevents a scheduled estimate being mistaken for realtime.
"""
from __future__ import annotations

import html
import re
import statistics
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import journey   # noqa: E402
import live      # noqa: E402
import timetables as tt   # noqa: E402
import day_trips          # noqa: E402

SITE = "https://hoki.co.nz"
DISPLAY_NAMES = {"Fruitvale": "Fruitvale Rd", "Waitemata": "Waitematā"}

# ONE PAGE PER AT ROUTE ID, not per colloquial line name.
#
# The first draft had "eastern" and "western" as separate entries both mapping
# to route `E-W`. They would have rendered two pages with identical station
# lists and near-identical text — textbook duplicate content, and Google picks
# one and drops the other. AT through-routes those services and names the
# route "Eastern / Western"; splitting them in the URL space would be claiming
# a structure the timetable does not have.
#
# So: one canonical page per route id, named as AT names it, and the
# colloquial names 301 in (see LINE_ALIASES) so "western line auckland" still
# lands somewhere real.
LINES: dict[str, dict] = {
    # at_name/at_note: AT's current public line names, from its City Rail Link
    # page (https://at.govt.nz/crl, last updated 25/11/2026, read 2026-12-10):
    # "The Southern line has become the South City line (S-C) ... passing
    # through the CRL loop", "The Eastern and Western lines have become the
    # East West line (E-W) ... via the CRL loop", "The Onehunga line has
    # become the Onehunga West line (O-W)". Display text only: slugs and
    # canonical URLs are deliberately unchanged.
    "southern-onehunga": {"routes": ["S-C"],  "name": "Southern Line",
                          "at_name": "South City line",
                          "at_note": ", running between Pukekohe and the city centre through the City Rail Link loop"},
    "eastern-western":   {"routes": ["E-W"],  "name": "Eastern & Western Line",
                          "at_name": "East West line",
                          "at_note": ", linking Swanson and Manukau via the City Rail Link loop"},
    "onehunga-western":  {"routes": ["O-W"],  "name": "Onehunga–West services",
                          "at_name": "Onehunga West line"},
    "te-huia":           {"routes": ["HUIA"], "name": "Te Huia"},
}

LINE_ALIASES: dict[str, str] = {
    "southern": "southern-onehunga",
    "eastern": "eastern-western",
    "western": "eastern-western",
    "east": "eastern-western",
    "west": "eastern-western",
    "onehunga": "onehunga-western",
    "huia": "te-huia",
}


# Renamed and colloquial station names, redirected to the current slug with a
# 301. These are not decoration: Britomart was renamed Waitematā, Mt Eden to
# Maungawhau and Aotea to Te Waihorotiu, and the old names are what people
# still type, link and search for. A 404 on /station/britomart would lose
# exactly the traffic these pages exist to catch. 301 (not an alias page) so
# there is one canonical URL per station and no duplicate content.
ALIASES: dict[str, str] = {
    "britomart": "waitemata",
    "waitemata-britomart": "waitemata",
    "waitematā": "waitemata",
    "mt-eden": "maungawhau",
    "mount-eden": "maungawhau",
    "maungawhau-mt-eden": "maungawhau",
    "aotea": "te-waihorotiu",
    "karangahape": "karanga-a-hape",
    "k-road": "karanga-a-hape",
    "takanini": "takaanini",      # the spelling without the long vowel
    "papakura-station": "papakura",
}


def station_slug(name: str) -> str:
    """'Baldwin Ave' -> 'baldwin-ave'. Lossy by design, so resolve by lookup."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower())
    return s.strip("-")


def stations() -> list[dict]:
    return journey.stations()


def station_by_slug(slug: str) -> dict | None:
    want = (slug or "").strip().lower()
    for s in stations():
        if station_slug(s["name"]) == want:
            return s
    return None


# Same slug function as stations, reused rather than duplicated: both are
# "AT display name -> URL-safe slug", lossy the same way, resolved by lookup
# the same way.
terminal_slug = station_slug


def ferry_terminals() -> list[dict]:
    return journey.ferry_terminals()


def ferry_terminal_by_slug(slug: str) -> dict | None:
    want = (slug or "").strip().lower()
    for t in ferry_terminals():
        if terminal_slug(t["name"]) == want:
            return t
    return None


def terminal_alias(slug: str) -> str | None:
    """Short place name -> canonical terminal slug, for a 301.

    AT's stop names make the canonical slugs long ("ferry-terminal-devonport");
    people and assistants type /terminal/devonport. The alias is the slug of
    the short place name (terminal_names()[1]), used only when exactly one
    terminal claims it, so an ambiguous place never redirects to a guess.
    """
    want = (slug or "").strip().lower()
    if not want or ferry_terminal_by_slug(want):
        return None
    hits = {terminal_slug(t["name"]) for t in ferry_terminals()
            if terminal_slug(terminal_names(t["name"])[1]) == want}
    return hits.pop() if len(hits) == 1 else None


def ferry_alias(slug: str) -> str | None:
    """Place name -> ferry route page path, for a 301 (/ferry/waiheke).

    "<place>-downtown" when that route exists (the city route is what a bare
    place name means: Waiheke has three Downtown routes and this picks AT's
    plain one). Otherwise only a single route starting from that place. Two
    or more candidates and no downtown route: no redirect, the 404 stands.
    """
    want = (slug or "").strip().lower()
    if not want or tt.ferry_by_slug(want):
        return None
    hit = tt.ferry_by_slug(f"{want}-downtown")
    if hit:
        return ferry_url(hit[1])
    cands = [e for _c, e in tt.ferry_routes() if (e.get("slug") or "").startswith(want + "-")]
    return ferry_url(cands[0]) if len(cands) == 1 else None


# Index-style URLs people guess. Each 301s to the hub that lists it, rather
# than serving a second page with the same list.
HUB_REDIRECTS: dict[str, str] = {
    "/station": "/stations",
    "/line": "/timetables#trains",
    "/lines": "/timetables#trains",
    "/timetable": "/timetables",
    "/ferry": "/timetables#ferries",
    "/ferries": "/timetables#ferries",
    "/terminal": "/stations#ferry-terminals",
    "/terminals": "/stations#ferry-terminals",
}


def terminal_names(name: str) -> tuple[str, str]:
    """AT terminal stop name -> (display name, short place name).

    AT names most terminals "Ferry Terminal - Half Moon Bay", which reads
    backwards in a heading and is not how anyone says it. The display name
    re-orders it ("Half Moon Bay Ferry Terminal"); the AT name is still shown
    on the page so it can be matched against AT's own signs and app. Two
    terminals share a place (Half Moon Bay, and Half Moon Bay - SeaLink), so
    the operator suffix is kept, which keeps every title unique.
    """
    n = (name or "").strip()
    m = re.match(r"^Ferry Terminal\s*-\s*(.+)$", n)
    if m:
        return f"{m.group(1)} Ferry Terminal", m.group(1)
    m = re.match(r"^(.+?) Ferry Terminal\s*-\s*(.+)$", n)
    if m:
        return f"{m.group(1)} Ferry Terminal ({m.group(2)})", f"{m.group(1)} ({m.group(2)})"
    m = re.match(r"^(.+?) Ferry Terminal$", n)
    if m:
        return n, m.group(1)
    return n, n


def _metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line (great-circle) distance in metres."""
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# Train station <-> ferry terminal cross-links. Straight-line distance only:
# no walking route is claimed, and the page says so. 1.2 km keeps it to the
# pairs where changing between train and ferry on foot is plausible
# (Waitematā and the Downtown terminal are ~0.3 km apart); a wider radius
# would start pairing places no one would walk between.
NEARBY_M = 1200


def _nearby(lat: float, lon: float, places: list[dict], limit: int = 3) -> list[tuple[dict, int]]:
    out = []
    for p in places:
        try:
            d = _metres(float(lat), float(lon), float(p["lat"]), float(p["lon"]))
        except (KeyError, TypeError, ValueError):
            continue
        if d <= NEARBY_M:
            out.append((p, int(round(d / 50.0) * 50) or 50))
    out.sort(key=lambda x: x[1])
    return out[:limit]


def _boardable_on(route: str, piers: set[str], day_iso: str) -> tuple[list[int], list[str]] | None:
    """Boardable departure minutes on one route from these piers on one date.

    Same rule as the departure board (journey.ferry_board): only trips whose
    GTFS service runs that date, never a trip's last call, never a
    drop-off-only (pickup_type 1) call. Returns (minutes, later pier codes),
    or None when the build carries no ferry calendar to decide with.
    """
    g = journey._ferry_geo()
    sdates = g.get("service_dates")
    if sdates is None:
        return None
    running = {s for s, ds in sdates.items() if day_iso in ds}
    times: list[int] = []
    later: list[str] = []
    for tr in g["trips"].values():
        if tr.get("route") != route or tr.get("service") not in running:
            continue
        calls = tr.get("calls") or []
        nopick = set(tr.get("nopick") or [])
        for i, (pier, t) in enumerate(calls[:-1]):
            if pier in piers and i not in nopick:
                times.append(t // 60)
                for p, _t in calls[i + 1:]:
                    if p not in later:
                        later.append(p)
    return times, later


def _terminal_sailings(code: str) -> tuple[list[dict], list[tuple[str, str]]]:
    """Scheduled sailings FROM one terminal, per route and day group.

    Never typed in. With a ferry calendar in the build (the normal case), a
    group's figures are the BOARDABLE departures from here on the group's own
    representative date (`date` in timetables.json, a date that ran that
    group's usual timetable), decided exactly as the departure board decides
    them: the trip runs that date, the call is not the trip's last, and it is
    not drop-off only. So the summary can never advertise a sailing the board
    would refuse, e.g. a Waiheke ferry that only sets down at Devonport
    (review t_35579c71). Without a calendar it falls back to the timetable
    grid: a time here with a later stop in the same row.

    `dests` is every later stop those sailings call at, as (code, timetable
    name) -- not just the last one, because a loop (Downtown -> Bayswater ->
    Birkenhead -> Downtown) would otherwise "go to" the terminal it left.
    Returns (per-route summaries, [(code, name)] of terminals that sail INTO
    this one), the latter so a terminal the timetable only lists as a
    destination can say so rather than look empty.
    """
    out: list[dict] = []
    arrivals_from: list[tuple[str, str]] = []
    fg = journey._ferry_geo()
    term = (fg.get("terminals") or {}).get(code) or {}
    piers = set(term.get("piers") or [code])
    pier_term = {p: c for c, t in (fg.get("terminals") or {}).items() for p in (t.get("piers") or [c])}
    for rc, e in tt.ferry_routes():
        slot_name: dict[str, str] = {}
        for d in e.get("dirs") or []:
            for s, n in zip(d.get("slots") or [], d.get("names") or []):
                slot_name.setdefault(s, n)
        groups = []
        for gi, g in enumerate(e.get("groups") or []):
            times: list[int] = []
            dests: list[tuple[str, str]] = []
            exact = _boardable_on(rc, piers, g["date"]) if g.get("date") else None
            for d in e.get("dirs") or []:
                slots = d.get("slots") or []
                names = d.get("names") or []
                for i, s in enumerate(slots):
                    if s != code:
                        continue
                    for r in tt.rows(d, gi):
                        if i >= len(r) or r[i] is None:
                            continue
                        later = [j for j in range(i + 1, len(r)) if r[j] is not None]
                        earlier = [j for j in range(0, i) if r[j] is not None]
                        if later and exact is None:
                            times.append(r[i])
                            for j in later:
                                k = (slots[j] if j < len(slots) else "",
                                     names[j] if j < len(names) else "")
                                if k[0] and k[0] != code and k not in dests:
                                    dests.append(k)
                        elif not later and earlier:
                            fn = names[earlier[0]] if earlier[0] < len(names) else ""
                            fc = slots[earlier[0]] if earlier[0] < len(slots) else ""
                            if fn and (fc, fn) not in arrivals_from:
                                arrivals_from.append((fc, fn))
            if exact is not None:
                times = exact[0]
                for p in exact[1]:
                    tc = pier_term.get(p, p)
                    k = (tc, slot_name.get(tc) or tt_short_name(fg, tc))
                    if tc != code and k not in dests:
                        dests.append(k)
            if times:
                groups.append({"g": g, "n": len(times), "first": min(times),
                               "last": max(times), "dests": dests})
        if groups:
            out.append({"route": e, "groups": groups})
    return out, arrivals_from


def tt_short_name(fg: dict, tcode: str) -> str:
    t = (fg.get("terminals") or {}).get(tcode) or {}
    return terminal_names(t.get("name") or tcode)[1]


def _routes_at(station: str) -> list[str]:
    """Which AT route ids call at this station, from the baked timetable.

    A timetable fact, so it is safe to bake into cached HTML — unlike a
    departure time. Derived from trips rather than hard-coded, so it cannot
    drift when AT renumbers a line.
    """
    geo = live.GEO
    ids = {sid for s in stations() if s["name"] == station for sid in s["ids"]}
    if not ids:
        return []
    out: set[str] = set()
    for tr in (geo.get("trips") or {}).values():
        if any(sid in ids for sid, _ in (tr.get("calls") or [])):
            r = tr.get("route")
            if r:
                out.add(r)
    return sorted(out)


def _line_stations(routes: list[str]) -> list[tuple[str, bool]]:
    """Stations served by these routes -> [(name, is_core)].

    MEASURED, not assumed. A handful of trips deviate from a line's normal
    path — 9 of 479 `S-C` trips call at Glen Innes — so a naive "any trip
    stops here" set put Glen Innes and Panmure on the Southern Line page.
    That is wrong in the way that matters: someone reads it, waits at Glen
    Innes for a Southern train, and one comes past roughly twice a day.

    The call frequencies are cleanly bimodal (S-C: 83-99% for its real
    stations, then a gap to 5.2%; the branch split sits at ~70% vs ~93%), so
    20% separates "on this line" from "the occasional diversion" with a wide
    margin. Below the threshold the station is dropped entirely rather than
    footnoted: a crawlable page is read without context.
    """
    geo = live.GEO
    stop_name = {}
    for s in stations():
        for sid in s["ids"]:
            stop_name[sid] = s["name"]
    trips = 0
    hits: dict[str, int] = {}
    for tr in (geo.get("trips") or {}).values():
        if tr.get("route") not in routes:
            continue
        trips += 1
        for n in {stop_name[sid] for sid, _ in (tr.get("calls") or [])
                  if sid in stop_name}:
            hits[n] = hits.get(n, 0) + 1
    if not trips:
        return []
    out = []
    for n, c in hits.items():
        share = c / trips
        if share < 0.20:
            continue                      # occasional diversion, not this line
        out.append((n, share >= 0.80))    # core vs branch/peak-only
    return sorted(out)


# --------------------------------------------------------------- reports

def _network_report(summary: dict) -> dict:
    """One honest aggregate of open vehicle faults across the fleet.

    These pages are cached and crawled, and a report belongs to a TRAIN, not
    to a station — so a station page cannot honestly say "avoid carriage 2
    here". What it can say is how much is open right now and what kind, and
    send the reader to the live map, which knows which train is in front of
    them. Counts only: no notes (rider-written, may name people), no set
    numbers (depot metadata).
    """
    trains = 0
    total = 0
    cats: dict[str, int] = {}
    for _sn, f in summary.items():
        if not isinstance(f, dict):
            continue
        n = f.get("n_neg")
        if n is None:
            n = f.get("n") or 0
        if not n:
            continue
        trains += 1
        total += n
        lbl = (f.get("top_fault_label") or f.get("top_category_label")
               or "report").lower()
        cats[lbl] = cats.get(lbl, 0) + n
    top = sorted(cats.items(), key=lambda kv: -kv[1])
    return {"trains": trains, "total": total, "top": top}


REPORTS_H2 = "Carriage reports: smells, cleanliness and more"


def _report_how_html() -> str:
    """What the rider reports are and how to make one, stated as it works.

    Verified against the app: the train popup on the live map has a
    "Report this train" button; categories are feedback.CATEGORIES; riders
    can confirm a smell is still there or say it is fine now, and two clear
    votes with no contradiction resolve it (feedback.CLEAR_MIN/MARGIN).
    These are rider reports, NOT Auckland Transport information, and the page
    must never let them read as official -- or let silence read as "clean".
    """
    return ('  <p class="sub">Hoki riders report problems against the train and carriage '
            'they were in: a smell, cleanliness, too hot or cold, crowding, damage, noise, '
            'rowdy behaviour, accessibility, or something good. To add one, tap the train on '
            'the <a href="/">live map</a> and choose &ldquo;Report this train&rdquo;; other '
            'riders can confirm a smell is still there or say it has gone. These are '
            'unverified rider reports, not Auckland Transport information, and no reports '
            'does not mean a carriage is fine.</p>')


def _report_html(summary: dict) -> list[str]:
    r = _network_report(summary)
    if not r["trains"]:
        return ['  <p class="ok">No open carriage reports anywhere on the '
                'network right now.</p>', _report_how_html()]
    t, n = r["trains"], r["total"]
    kinds = ", ".join(f"{_esc(k)} ({v})" for k, v in r["top"][:4])
    return [
        f'  <div class="warn">{n} open report{"s" if n != 1 else ""} across '
        f'{t} train{"s" if t != 1 else ""} right now'
        + (f" &mdash; {kinds}" if kinds else "") + '.</div>',
        '  <p class="sub">Riders report against the carriage they were in. '
        'A report follows the <em>train</em>, not the station, so open the '
        '<a href="/">live map</a> or the departure board above to see whether '
        'the one you are waiting for is affected &mdash; it will tell you '
        'which carriages to avoid.</p>',
        _report_how_html(),
    ]


# --------------------------------------------------------------- rendering

def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def _shell(*, title: str, desc: str, canonical: str, h1: str, body: str,
           jsonld: str = "", footer: str | None = None) -> str:
    """One template for every page.

    Plain server-rendered HTML with its own title/description/canonical — the
    point of the exercise. It links back to the map and carries the same
    header mark, but deliberately does NOT load Leaflet or the app: a crawler
    (and a rider on a slow connection) should get the answer as text.
    """
    if footer is None:
        footer = ("Live positions and reports come from riders and from Auckland Transport&rsquo;s\n"
                  "    open data. Report counts on this page are open reports at the time it was\n"
                  "    served &mdash; the <a href=\"/\">live map</a> is always current.")
    return f"""<!doctype html>
<html lang="en-nz">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<meta name="description" content="{_esc(desc)}">
<link rel="canonical" href="{_esc(canonical)}">
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon.png">
<link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.png">
<link rel="manifest" href="/static/manifest.webmanifest">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Hoki Trains">
<meta property="og:locale" content="en_NZ">
<meta property="og:title" content="{_esc(title)}">
<meta property="og:description" content="{_esc(desc)}">
<meta property="og:url" content="{_esc(canonical)}">
<meta property="og:image" content="{SITE}/static/share-card.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="Hoki Trains — Auckland live train and ferry map">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{SITE}/static/share-card.png">
{jsonld}
<style>
  /* Hikari daylight, the map's default skin, for the server-rendered pages:
     white car-body cards with a sky inner line, pixel-face headings, the
     livery band (2px copper over ao) as the rule under section titles, and
     the map header's sky + Auckland horizon as the page header. Fonts are the
     map's own self-hosted Latin subsets (23 KB, no third-party request). */
  @import url('/static/fonts/pixelfonts.css');
  :root {{ --bg:#ffffff; --fg:#15202e; --muted:#566675; --line:#c4d9ea;
          --sky:#d8ecf9; --skyhi:#eef7fd; --ao:#16417a; --copper:#c7a252;
          --pine:#2a6137; --shadow:rgba(21,101,168,.24); --focus:#16417a; }}
  html,body {{ margin:0; background:var(--bg); color:var(--fg);
               font:15px/1.5 "Segoe UI",system-ui,sans-serif; }}
  .hk {{ height:88px; position:relative;
         background:
           url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='200' height='28' shape-rendering='crispEdges'%3E%3Cpath fill='%237cbf63' d='M0 22h2v6h-2zM2 22h2v6h-2zM4 22h2v6h-2zM6 22h2v6h-2zM8 22h2v6h-2zM10 22h2v6h-2zM12 22h2v6h-2zM14 22h2v6h-2zM16 22h2v6h-2zM18 22h2v6h-2zM20 22h2v6h-2zM22 22h2v6h-2zM24 22h2v6h-2zM26 20h2v8h-2zM28 18h2v10h-2zM30 16h2v12h-2zM32 16h2v12h-2zM34 14h2v14h-2zM36 12h2v16h-2zM38 10h2v18h-2zM40 8h2v20h-2zM42 10h2v18h-2zM44 8h2v20h-2zM46 8h2v20h-2zM48 10h2v18h-2zM50 8h2v20h-2zM52 10h2v18h-2zM54 12h2v16h-2zM56 14h2v14h-2zM58 16h2v12h-2zM60 16h2v12h-2zM62 18h2v10h-2zM64 20h2v8h-2zM66 22h2v6h-2zM68 24h2v4h-2zM70 24h2v4h-2zM72 26h2v2h-2zM74 26h2v2h-2zM76 26h2v2h-2zM78 26h2v2h-2zM80 26h2v2h-2zM82 26h2v2h-2zM84 24h2v4h-2zM86 24h2v4h-2zM88 24h2v4h-2zM90 24h2v4h-2zM92 24h2v4h-2zM94 24h2v4h-2zM96 22h2v6h-2zM98 22h2v6h-2zM100 22h2v6h-2zM102 22h2v6h-2zM104 22h2v6h-2zM106 22h2v6h-2zM108 22h2v6h-2zM110 22h2v6h-2zM112 22h2v6h-2zM114 22h2v6h-2zM116 22h2v6h-2zM118 22h2v6h-2zM120 22h2v6h-2zM122 22h2v6h-2zM124 22h2v6h-2zM126 22h2v6h-2zM128 22h2v6h-2zM130 22h2v6h-2zM132 22h2v6h-2zM134 22h2v6h-2zM136 20h2v8h-2zM138 20h2v8h-2zM140 20h2v8h-2zM142 20h2v8h-2zM144 20h2v8h-2zM146 20h2v8h-2zM148 18h2v10h-2zM150 18h2v10h-2zM152 20h2v8h-2zM154 20h2v8h-2zM156 22h2v6h-2zM158 24h2v4h-2zM160 24h2v4h-2zM162 24h2v4h-2zM164 24h2v4h-2zM166 24h2v4h-2zM168 24h2v4h-2zM170 24h2v4h-2zM172 24h2v4h-2zM174 24h2v4h-2zM176 24h2v4h-2zM178 24h2v4h-2zM180 24h2v4h-2zM182 24h2v4h-2zM184 26h2v2h-2zM186 26h2v2h-2zM188 26h2v2h-2zM190 26h2v2h-2zM192 26h2v2h-2z'/%3E%3Cpath fill='%232a6137' d='M0 22h2v2h-2zM2 22h2v2h-2zM4 22h2v2h-2zM6 22h2v2h-2zM8 22h2v2h-2zM10 22h2v2h-2zM12 22h2v2h-2zM14 22h2v2h-2zM16 22h2v2h-2zM18 22h2v2h-2zM20 22h2v2h-2zM22 22h2v2h-2zM24 22h2v2h-2zM26 20h2v2h-2zM28 18h2v2h-2zM30 16h2v2h-2zM32 16h2v2h-2zM34 14h2v2h-2zM36 12h2v2h-2zM38 10h2v2h-2zM40 8h2v2h-2zM42 10h2v2h-2zM44 8h2v2h-2zM46 8h2v2h-2zM48 10h2v2h-2zM50 8h2v2h-2zM52 10h2v2h-2zM54 12h2v2h-2zM56 14h2v2h-2zM58 16h2v2h-2zM60 16h2v2h-2zM62 18h2v2h-2zM64 20h2v2h-2zM66 22h2v2h-2zM68 24h2v2h-2zM70 24h2v2h-2zM72 26h2v2h-2zM74 26h2v2h-2zM76 26h2v2h-2zM78 26h2v2h-2zM80 26h2v2h-2zM82 26h2v2h-2zM84 24h2v2h-2zM86 24h2v2h-2zM88 24h2v2h-2zM90 24h2v2h-2zM92 24h2v2h-2zM94 24h2v2h-2zM96 22h2v2h-2zM98 22h2v2h-2zM100 22h2v2h-2zM102 22h2v2h-2zM104 22h2v2h-2zM106 22h2v2h-2zM108 22h2v2h-2zM110 22h2v2h-2zM112 22h2v2h-2zM114 22h2v2h-2zM116 22h2v2h-2zM118 22h2v2h-2zM120 22h2v2h-2zM122 22h2v2h-2zM124 22h2v2h-2zM126 22h2v2h-2zM128 22h2v2h-2zM130 22h2v2h-2zM132 22h2v2h-2zM134 22h2v2h-2zM136 20h2v2h-2zM138 20h2v2h-2zM140 20h2v2h-2zM142 20h2v2h-2zM144 20h2v2h-2zM146 20h2v2h-2zM148 18h2v2h-2zM150 18h2v2h-2zM152 20h2v2h-2zM154 20h2v2h-2zM156 22h2v2h-2zM158 24h2v2h-2zM160 24h2v2h-2zM162 24h2v2h-2zM164 24h2v2h-2zM166 24h2v2h-2zM168 24h2v2h-2zM170 24h2v2h-2zM172 24h2v2h-2zM174 24h2v2h-2zM176 24h2v2h-2zM178 24h2v2h-2zM180 24h2v2h-2zM182 24h2v2h-2zM184 26h2v2h-2zM186 26h2v2h-2zM188 26h2v2h-2zM190 26h2v2h-2zM192 26h2v2h-2z'/%3E%3Cpath fill='%239fd684' d='M14 25h2v2h-2z'/%3E%3Cpath fill='%239fd684' d='M46 11h2v2h-2z'/%3E%3Cpath fill='%239fd684' d='M120 25h2v2h-2z'/%3E%3Cpath fill='%239fd684' d='M140 23h2v2h-2z'/%3E%3C/svg%3E") no-repeat 0 calc(100% - 8px) / 200px 28px,
    url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='124' height='20' shape-rendering='crispEdges'%3E%3Cpath fill='%236f9e8c' d='M0 18h2v2h-2zM2 18h2v2h-2zM4 18h2v2h-2zM6 18h2v2h-2zM8 18h2v2h-2zM10 18h2v2h-2zM12 18h2v2h-2zM14 18h2v2h-2zM16 16h2v4h-2zM18 16h2v4h-2zM20 16h2v4h-2zM22 16h2v4h-2zM24 16h2v4h-2zM26 14h2v6h-2zM28 14h2v6h-2zM30 14h2v6h-2zM32 14h2v6h-2zM34 12h2v8h-2zM36 12h2v8h-2zM38 12h2v8h-2zM40 10h2v10h-2zM42 10h2v10h-2zM44 10h2v10h-2zM46 10h2v10h-2zM48 8h2v12h-2zM50 8h2v12h-2zM52 8h2v12h-2zM54 4h2v16h-2zM56 4h2v16h-2zM58 4h2v16h-2zM60 2h2v18h-2zM62 2h2v18h-2zM64 2h2v18h-2zM66 2h2v18h-2zM68 4h2v16h-2zM70 8h2v12h-2zM72 8h2v12h-2zM74 8h2v12h-2zM76 10h2v10h-2zM78 10h2v10h-2zM80 10h2v10h-2zM82 10h2v10h-2zM84 12h2v8h-2zM86 12h2v8h-2zM88 12h2v8h-2zM90 14h2v6h-2zM92 14h2v6h-2zM94 14h2v6h-2zM96 14h2v6h-2zM98 16h2v4h-2zM100 16h2v4h-2zM102 16h2v4h-2zM104 16h2v4h-2zM106 16h2v4h-2zM108 18h2v2h-2zM110 18h2v2h-2zM112 18h2v2h-2zM114 18h2v2h-2zM116 18h2v2h-2zM118 18h2v2h-2zM120 18h2v2h-2zM122 18h2v2h-2z'/%3E%3Cpath fill='%23557f70' d='M0 18h2v2h-2zM2 18h2v2h-2zM4 18h2v2h-2zM6 18h2v2h-2zM8 18h2v2h-2zM10 18h2v2h-2zM12 18h2v2h-2zM14 18h2v2h-2zM16 16h2v2h-2zM18 16h2v2h-2zM20 16h2v2h-2zM22 16h2v2h-2zM24 16h2v2h-2zM26 14h2v2h-2zM28 14h2v2h-2zM30 14h2v2h-2zM32 14h2v2h-2zM34 12h2v2h-2zM36 12h2v2h-2zM38 12h2v2h-2zM40 10h2v2h-2zM42 10h2v2h-2zM44 10h2v2h-2zM46 10h2v2h-2zM48 8h2v2h-2zM50 8h2v2h-2zM52 8h2v2h-2zM54 4h2v2h-2zM56 4h2v2h-2zM58 4h2v2h-2zM60 2h2v2h-2zM62 2h2v2h-2zM64 2h2v2h-2zM66 2h2v2h-2zM68 4h2v2h-2zM70 8h2v2h-2zM72 8h2v2h-2zM74 8h2v2h-2zM76 10h2v2h-2zM78 10h2v2h-2zM80 10h2v2h-2zM82 10h2v2h-2zM84 12h2v2h-2zM86 12h2v2h-2zM88 12h2v2h-2zM90 14h2v2h-2zM92 14h2v2h-2zM94 14h2v2h-2zM96 14h2v2h-2zM98 16h2v2h-2zM100 16h2v2h-2zM102 16h2v2h-2zM104 16h2v2h-2zM106 16h2v2h-2zM108 18h2v2h-2zM110 18h2v2h-2zM112 18h2v2h-2zM114 18h2v2h-2zM116 18h2v2h-2zM118 18h2v2h-2zM120 18h2v2h-2zM122 18h2v2h-2z'/%3E%3Cpath fill='%2386b5a2' d='M42 12h12v2h-12z'/%3E%3C/svg%3E") no-repeat calc(100% - 10px) calc(100% - 12px) / 124px 20px,
    linear-gradient(#a8d8f3, #a8d8f3) no-repeat 0 calc(100% - 8px) / 100% 6px,
    linear-gradient(#cbe8f8, #cbe8f8) no-repeat 0 calc(100% - 14px) / 100% 2px,
           linear-gradient(to bottom, var(--skyhi) 0 40%, var(--sky) 40% calc(100% - 8px),
                           var(--copper) calc(100% - 8px) calc(100% - 6px), var(--ao) calc(100% - 6px) 100%);
         image-rendering:pixelated; }}
  .hkin {{ max-width:720px; margin:0 auto; padding:14px 16px 0; }}
  .hk.wide .hkin {{ max-width:1100px; }}
  .hkbrand {{ display:inline-flex; align-items:baseline; gap:10px; color:var(--ao);
              text-decoration:none; min-height:44px; }}
  .hkword {{ font-family:'Press Start 2P',monospace; font-size:16px; }}
  .hksub {{ font-family:'Pixelify Sans',monospace; font-size:14px; opacity:.85; }}
  .hkbrand:hover .hksub {{ text-decoration:underline; }}
  main {{ max-width:720px; margin:0 auto; padding:10px 16px 60px; }}
  main.wide {{ max-width:1100px; }}
  a {{ color:var(--ao); }}
  a:focus-visible, .chip:focus-visible, .mapcta:focus-visible {{ outline:3px solid var(--copper); outline-offset:2px; }}
  /* Long, descriptive SEO titles: the rounder pixel face stays legible over
     two or three lines where Press Start 2P turns into a wall. */
  h1 {{ font-family:'Pixelify Sans',monospace; font-weight:700; font-size:25px;
        line-height:1.2; color:var(--ao); margin:18px 0 10px; }}
  h2 {{ font-family:'Press Start 2P',monospace; font-weight:normal; font-size:9px;
        letter-spacing:.02em; text-transform:uppercase; color:var(--ao);
        margin:26px 0 8px; padding-bottom:10px;
        background:linear-gradient(to top, var(--ao) 0 3px, var(--copper) 3px 5px, transparent 5px) no-repeat; }}
  h3 {{ font-size:15px; margin:16px 0 6px; }}
  h3 a {{ font-family:'Pixelify Sans',monospace; font-size:17px; }}
  .sub {{ color:var(--muted); font-size:13px; margin:0 0 6px; }}
  .card {{ background:#fff; border:2px solid var(--ao);
           box-shadow:inset 0 0 0 2px #fff, inset 0 0 0 4px var(--sky), 4px 4px 0 0 var(--shadow);
           padding:14px 16px; margin:12px 0; }}
  .card code {{ font-size:11.5px; overflow-wrap:anywhere; color:var(--muted); }}
  .warn {{ background:#fff3c4; color:#4a3700; border:2px solid #b8860b;
           padding:8px 10px; margin:8px 0; font-size:13.5px; }}
  .warn a {{ color:#4a3700; }}
  .ok {{ color:var(--pine); font-size:13.5px; }}
  ul.cols {{ list-style:none; padding:0; margin:0; display:flex;
             flex-wrap:wrap; gap:8px 8px; }}
  ul.cols li {{ margin:0; }}
  .chip {{ display:inline-flex; align-items:center; min-height:40px; box-sizing:border-box;
           padding:0 12px; background:#fff; color:var(--ao);
           border:2px solid #9db3c9; box-shadow:none;
           font-family:'Pixelify Sans',monospace; font-size:14px; text-decoration:none; }}
  .chip:hover {{ background:var(--skyhi); border-color:var(--ao); }}
  .chip[aria-current] {{ background:var(--ao); color:#fff; border-color:var(--ao);
                         box-shadow:inset 0 -2px 0 var(--copper), 2px 2px 0 0 var(--shadow); }}
  .mapcta {{ display:inline-flex; align-items:center; gap:8px; min-height:44px;
             box-sizing:border-box; padding:0 14px; margin-top:8px;
             background:var(--ao); color:#fff; text-decoration:none; font-size:14px;
             box-shadow:inset 0 -3px 0 var(--copper), 4px 4px 0 0 var(--shadow); }}
  .mapcta::before {{ content:'A'; font-family:'Press Start 2P',monospace; font-size:8px;
                     line-height:1; padding:4px 5px; background:#fff; color:var(--ao); }}
  /* Timetable grid. The wrapper scrolls in BOTH axes so the sticky header
     row works (a sticky element sticks to its nearest scroll container) and
     a phone scrolls sideways through the stations instead of squashing them.
     The first column (the origin) sticks too, so a row stays identifiable
     however far right you scroll, and each new hour starts under a firmer
     rule so the eye can jump to "around 8". */
  .ttwrap {{ overflow:auto; max-height:78vh; border:2px solid var(--ao);
             box-shadow:4px 4px 0 0 var(--shadow); background:#fff;
             margin:10px 0 6px; -webkit-overflow-scrolling:touch; }}
  table.tt {{ border-collapse:separate; border-spacing:0; font-size:13.5px;
              font-variant-numeric:tabular-nums; }}
  table.tt:not(.many) {{ width:100%; }}
  table.tt th, table.tt td {{ padding:5px 8px; border-bottom:1px solid #e3edf6;
                              white-space:nowrap; text-align:center; }}
  table.tt thead th {{ position:sticky; top:0; background:var(--skyhi); z-index:2;
                       vertical-align:bottom; font-weight:normal;
                       font-family:'Pixelify Sans',monospace; font-size:13px;
                       border-bottom:2px solid var(--ao); }}
  table.tt.many thead th {{ writing-mode:vertical-rl; transform:rotate(180deg);
                            text-align:left; padding:8px 5px; max-height:140px; }}
  table.tt thead th a {{ text-decoration:none; }}
  table.tt thead th a:hover {{ text-decoration:underline; }}
  table.tt th:first-child, table.tt td:first-child {{ position:sticky; left:0; z-index:1;
      background:#fff; box-shadow:inset -2px 0 0 var(--sky); }}
  table.tt thead th:first-child {{ z-index:3; background:var(--skyhi); }}
  table.tt td.x {{ color:#9aa8b6; }}
  table.tt tbody tr:nth-child(even) td {{ background:#f6fafd; }}
  table.tt tbody tr.hr td {{ border-top:2px solid #9db3c9; }}
  table.tt tbody tr:hover td {{ background:var(--sky); }}
  .sr {{ position:absolute; width:1px; height:1px; overflow:hidden;
         clip:rect(0 0 0 0); white-space:nowrap; }}
  /* Small summary tables (terminal sailings): plain, readable, no scroll box. */
  table.sum {{ border-collapse:collapse; font-size:13.5px; margin:6px 0 4px;
               font-variant-numeric:tabular-nums; width:100%; }}
  table.sum th, table.sum td {{ text-align:left; padding:5px 8px; border-bottom:1px solid #e3edf6;
                                vertical-align:top; }}
  table.sum thead th {{ background:var(--skyhi); font-weight:600; font-size:12.5px;
                        border-bottom:2px solid var(--ao); }}
  ul.alerts {{ list-style:none; padding:0; margin:8px 0; }}
  ul.alerts li {{ margin:0 0 8px; }}
  /* Next departures as the map's station board: dusk ao ground, amber
     times, white destinations (contrast on #0f2f5c: amber 7.25, white 12.4,
     sky 8.9 -- all AAA). */
  ul.deps {{ list-style:none; margin:8px 0; padding:4px 0; background:#0f2f5c;
             border:2px solid var(--ao); box-shadow:inset 0 0 0 1px #24508a, 4px 4px 0 0 var(--shadow); }}
  ul.deps li {{ padding:7px 12px; border-bottom:1px solid #1d4374; }}
  ul.deps li:last-child {{ border-bottom:0; }}
  ul.deps strong {{ font-weight:normal; color:#b9d7ee; font-size:14px; }}
  ul.deps .dt {{ font-family:'Press Start 2P',monospace; font-size:11px; color:#ffb000;
                 text-shadow:0 0 4px rgba(255,176,0,.35); }}
  ul.deps .dd {{ color:#f4f8fc; font-weight:600; }}
  footer {{ margin-top:32px; color:var(--muted); font-size:12px;
            border-top:1px dashed var(--line); padding-top:12px; }}
</style>
</head>
<body>
<header class="hk{' wide' if 'class="ttwrap"' in body else ''}"><div class="hkin">
  <a class="hkbrand" href="/"><span class="hkword">HOKI</span>
  <span class="hksub">Auckland live train &amp; ferry map</span></a>
</div></header>
<main{' class="wide"' if 'class="ttwrap"' in body else ''}>
  <h1>{_esc(h1)}</h1>
{body}
  <footer>
    {footer}
    <p><a href="/delays">Delays now</a> &middot; <a href="/stations">All stations</a> &middot; <a href="/timetables">Timetables</a>
    &middot; <a href="/day-trips">Day trips</a> &middot; <a href="/privacy">Privacy</a></p>
  </footer>
</main>
</body>
</html>
"""


def _breadcrumb(items: list[tuple[str, str]]) -> str:
    rows = [{"@type": "ListItem", "position": i,
             "name": name, "item": url}
            for i, (name, url) in enumerate(items, 1)]
    return ('<script type="application/ld+json">' + _json_obj({
        "@context": "https://schema.org", "@type": "BreadcrumbList",
        "itemListElement": rows}) + '</script>')


def _json_obj(value: dict) -> str:
    import json as _j
    return _j.dumps(value, separators=(",", ":")).replace("</", "<\\/")


def _station_ids(name: str) -> set[str]:
    return {sid for s in stations() if s["name"] == name for sid in s["ids"]}


def _route_display(route: str) -> str:
    """Rider-facing route name; GTFS short codes never appear in HTML."""
    return next((meta["name"] for meta in LINES.values() if route in meta["routes"]),
                (live.GEO.get("routes", {}).get(route) or {}).get("name") or route)


def _station_facts(name: str, routes: list[str]) -> tuple[list[tuple[str, str]], int | None]:
    """Return adjacent stations and median scheduled minutes to Waitematā."""
    geo = live.GEO
    ids = _station_ids(name)
    stop_names = {sid: next((s["name"] for s in stations() if sid in s["ids"]), "")
                  for sid in (geo.get("stops") or {})}
    neighbours: dict[str, set[str]] = {}
    times: list[int] = []
    for tr in (geo.get("trips") or {}).values():
        if tr.get("route") not in routes:
            continue
        route = _route_display(tr.get("route") or "")
        calls = tr.get("calls") or []
        for i, (sid, _) in enumerate(calls):
            if sid not in ids:
                continue
            for j in (i - 1, i + 1):
                if 0 <= j < len(calls):
                    neighbour = stop_names.get(calls[j][0])
                    if neighbour and neighbour != name:
                        neighbours.setdefault(neighbour, set()).add(route)
            for j, (sid2, t2) in enumerate(calls):
                if stop_names.get(sid2) == "Waitemata" and j > i:
                    times.append(round((t2 - calls[i][1]) / 60))
    # A station is one neighbour even when two through-routes call there.
    return sorted(((n, " / ".join(sorted(rs))) for n, rs in neighbours.items()),
                  key=lambda x: x[0]), (round(statistics.median(times)) if times else None)


def _hm(s: str) -> int | None:
    m = re.match(r"^(\d{1,2}):(\d{2})$", str(s or ""))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def _delay_text(d: dict) -> str | None:
    """Expected vs scheduled, for a row AT is tracking. None if unknowable.

    Only for live rows: board.to_departures() sets live=True exactly when
    `dep` is AT's expected time for a tracked vehicle, and `scheduled` is
    AT's own scheduled time for that stop. Both are whole minutes, so the
    difference is to the minute; across midnight it wraps.
    """
    if not d.get("live"):
        return None
    dep, sch = _hm(d.get("dep")), _hm(d.get("scheduled"))
    if dep is None or sch is None:
        return None
    diff = (dep - sch + 720) % 1440 - 720
    # Both times are truncated to the minute, so +-1 is noise, not a delay.
    if abs(diff) <= 1:
        return "within a minute of schedule"
    word = "late" if diff > 0 else "early"
    return f"about {abs(diff)} min {word} (scheduled {d.get('scheduled')})"


def _asof_when(as_of):
    """`as_of` (aware datetime or ISO string; None/naive/bad means now) in Auckland time."""
    from datetime import datetime as _dt
    when = as_of
    if isinstance(when, str):
        try:
            when = _dt.fromisoformat(when)
        except ValueError:
            when = None
    if not isinstance(when, _dt) or when.tzinfo is None:
        when = journey.akl_now()
    return when.astimezone(journey.AKL)


def _asof_shown(when) -> str:
    return (f"{when:%H:%M} {when.tzname() or ''}, {when:%A} {when.day} "
            f"{when:%B %Y}").replace("  ", " ")


def _asof_html(as_of, live_href: str, live_label: str = "open live departures",
               text_href: str | None = None) -> list[str]:
    """When this board was built, in Auckland time, plus where to get it fresh.

    Search engines and AI assistants often read a saved copy of a page hours
    later. Without a time on the board, a reader of that copy cannot tell an
    old snapshot from the current one (an assistant read a morning copy of a
    station page in the evening and could only guess it was out of date).
    `as_of` is an aware datetime or an ISO string; None means now.

    `text_href` is the keyless plain-text board (next.txt). Assistants that
    browse cannot send an API key, so this is the link that lets them read
    current times instead of a stale copy of this page.
    """
    when = _asof_when(as_of)
    agents = ('Software and AI agents: current data is described '
              'in <a href="/llms.txt">/llms.txt</a>.')
    if text_href:
        agents = ('AI assistants and software: <a href="' + _esc(text_href) + '">'
                  + _esc(text_href) + '</a> has these departures as plain text, read '
                  'fresh on every request with no key; <a href="/llms.txt">/llms.txt</a> '
                  'describes all agent access.')
    return ['  <p class="sub asof">Departures as of <time datetime="'
            + _esc(when.isoformat(timespec="seconds")) + '">' + _esc(_asof_shown(when)) + '</time>. '
            'If you are reading a saved copy of this page and that time is not a few minutes '
            'ago, these times are out of date: <a href="' + _esc(live_href)
            + '">' + _esc(live_label) + '</a>. ' + agents + '</p>']


# ------------------------------------------------ plain-text boards (next.txt)
# For assistants that browse (ChatGPT, Claude, Perplexity...): they cannot send
# an API key, and they often answer from a search engine's saved copy of a
# station page. These are tiny, keyless, never cached, and say when they were
# built in a form a model reads correctly. Same data and caches as the page.

NEXT_TXT_HEADERS = {
    "Cache-Control": "no-store, max-age=0",
    # Keep them out of search indexes: an indexed copy is exactly the stale
    # snapshot this exists to avoid. Fetching directly is unaffected.
    "X-Robots-Tag": "noindex",
}


def _text_row(d: dict, source: str) -> str:
    bits = [str(d.get("dep") or "?"), "to " + str(d.get("dest") or "the listed destination")]
    if d.get("route"):
        bits.append(_route_display(str(d["route"])))
    if d.get("platform"):
        bits.append("platform " + str(d["platform"]))
    if d.get("cancelled"):
        bits.append("CANCELLED by AT")
    elif source == "at-live":
        dl = _delay_text(d)
        if dl:
            bits.append("live: expected, " + dl)
        elif d.get("live"):
            bits.append("live: expected time, tracked by AT")
        else:
            bits.append("scheduled time, not tracked")
    else:
        bits.append("scheduled (timetable)")
    skipped = [str(s) for s in (d.get("skipped_stops") or []) if s]
    if skipped and not d.get("cancelled"):
        bits.append("will not stop at " + ", ".join(skipped))
    return "- " + " | ".join(bits)


def _text_header(title: str, when, page: str, live: str) -> list[str]:
    from datetime import timezone as _tz
    utc = when.astimezone(_tz.utc)
    return [
        f"# {title}",
        "",
        f"As of: {_asof_shown(when)} ({when.isoformat(timespec='seconds')}, "
        f"{utc:%Y-%m-%dT%H:%M:%SZ})",
        "This text is built fresh on every request. If the time above is more than a few",
        "minutes before now, you are reading a saved copy: fetch this URL again.",
        f"Page: https://hoki.co.nz{page}   Live map: https://hoki.co.nz{live}",
        "",
    ]


def station_next_text(st: dict, departures: list[dict] | None, source: str,
                      cancellations_checked: bool = True, as_of=None) -> str:
    """Plain-text next departures for one rail station (/station/<slug>/next.txt)."""
    when = _asof_when(as_of)
    slug = station_slug(st["name"])
    out = _text_header(f"Next trains from {st['name']} station, Auckland", when,
                       f"/station/{slug}", f"/?station={slug}")
    if source == "at-live":
        out.append("Source: Auckland Transport live departure board. Rows marked live are AT's")
        out.append("expected times for tracked trains; others are scheduled times.")
    else:
        out.append("Source: published timetable (AT live times were unavailable just now),")
        out.append("so these times do not show delays.")
        out.append("Cancellations AT has published are marked." if cancellations_checked else
                   "AT's cancellation data could not be checked just now, so a listed train "
                   "may have been cancelled.")
    out.append("")
    deps = list(departures or [])[:6]
    out.extend(_text_row(d, source) for d in deps)
    if not deps:
        out.append("No upcoming departures are available right now.")
    out += ["", "Contains data from Auckland Transport (AT), CC BY 4.0. Hoki is independent of AT",
            "and gives no accuracy guarantee; for journeys that matter, check AT.",
            "Other stations: https://hoki.co.nz/station/<name>/next.txt   Agent API: https://hoki.co.nz/llms.txt", ""]
    return "\n".join(out)


def terminal_next_text(term: dict, board: dict | None) -> str:
    """Plain-text next sailings for one ferry terminal (/terminal/<slug>/next.txt)."""
    board = board or {}
    when = _asof_when(board.get("now"))
    slug = terminal_slug(term["name"])
    name = re.sub(r"^Ferry Terminal - ", "", term["name"])
    out = _text_header(f"Next ferries from {name}, Auckland", when,
                       f"/terminal/{slug}", f"/?ferry={slug}")
    if board.get("status") == "unavailable":
        out += [str(board.get("note") or "The timetable cannot confirm today's sailings."),
                "So no sailing times are given. Check with the operator or Auckland Transport."]
    else:
        out.append("Source: published timetable (scheduled times; ferries can run early, late")
        out.append("or not at all). \"live vessel\" means a vessel on that sailing is reporting GPS.")
        out.append("")
        deps = list(board.get("departures") or [])[:6]
        for d in deps:
            bits = [str(d.get("dep") or "?"), "to " + str(d.get("dest") or "the listed destination")]
            if d.get("route"):
                hit = tt.ferry_by_code(str(d["route"]))
                bits.append(hit[1]["name"] if hit else str(d["route"]))
            if d.get("pier"):
                bits.append(str(d["pier"]))
            if d.get("live"):
                bits.append("live vessel")
            out.append("- " + " | ".join(bits))
        if not deps:
            out.append("No sailings are scheduled to leave here in the next two hours.")
    out += ["", "Contains data from Auckland Transport (AT), CC BY 4.0. Hoki is independent of AT",
            "and gives no accuracy guarantee.", ""]
    return "\n".join(out)


def _departure_html(departures: list[dict] | None, source: str,
                    cancellations_checked: bool = True, as_of=None,
                    live_href: str = "/", text_href: str | None = None) -> list[str]:
    rows = ['  <h2>Next departures</h2>']
    rows.extend(_asof_html(as_of, live_href, text_href=text_href))
    if source == "at-live":
        rows.append('  <p class="sub">Showing the next services (live departures from Auckland '
                    'Transport). Where AT is tracking the train, the expected time is shown, with '
                    'how late or early it is when AT gives a scheduled time to compare; other '
                    'rows are the scheduled time.</p>')
    else:
        rows.append('  <p class="sub">Showing the next services (scheduled departures from the '
                    'timetable). Live times were not available, so these do not show delays. '
                    + ('Cancellations and skipped stops AT has published are marked.'
                       if cancellations_checked else
                       '<strong>AT&rsquo;s cancellation data could not be checked just now</strong>, '
                       'so a listed train may have been cancelled.')
                    + '</p>')
    if not departures:
        rows.append('  <p>No upcoming departures are available right now.</p>')
        return rows
    # Same text as before ("18:51 · Newmarket · Southern Line · platform 1");
    # the spans only let the page style it as the map's departure board.
    rows.append('  <ul class="deps">')
    for d in departures[:6]:
        bits = [f'<span class="dt">{_esc(str(d.get("dep") or ""))}</span>',
                f'<span class="dd">{_esc(str(d.get("dest") or "the listed destination"))}</span>']
        if d.get("route"): bits.append(f'<span class="dl">{_esc(_route_display(str(d["route"])))}</span>')
        if d.get("platform"): bits.append(f'<span class="dp">platform {_esc(str(d["platform"]))}</span>')
        if d.get("cancelled"):
            bits.append('<span class="dx">cancelled by AT</span>')
        else:
            if source == "at-live":
                dl = _delay_text(d)
                if dl:
                    bits.append(f'<span class="dy">expected, {_esc(dl)}</span>')
                elif d.get("live"):
                    # board.to_departures() set live=True: `dep` IS AT's
                    # expected time for a tracked train. AT gave no scheduled
                    # time to compare with, so say expected, not "scheduled"
                    # (review t_35579c71), and claim no delay either way.
                    bits.append('<span class="dy">expected time, tracked by AT '
                                '(no scheduled time given to compare)</span>')
                else:
                    bits.append('<span class="dy">scheduled time, not tracked</span>')
            skipped = [str(s) for s in (d.get("skipped_stops") or []) if s]
            if skipped:
                bits.append('<span class="dx">AT says it will not stop at '
                            + _esc(", ".join(skipped)) + '</span>')
        rows.append('    <li><strong>' + ' · '.join(bits) + '</strong></li>')
    rows.append('  </ul>')
    return rows


def _alerts_html(alerts: dict | None, station: str, routes: list[str],
                 scope: str = "this station or its lines", n_up: int = 2) -> list[str]:
    """In-force AT service alerts for this station or a line calling here.

    Matched on the same ids as the map (alertsForService in index.html): the
    station name the server resolved from AT stop ids, or the AT route id
    prefix-matched on the short route code. Never on alert text. These are
    Auckland Transport's own notices, labelled as such -- unlike rider
    reports below them.
    """
    out = ['  <h2>Service alerts</h2>']
    if not isinstance(alerts, dict) or (alerts.get("error") and not alerts.get("now")
                                         and not alerts.get("upcoming")):
        out.append('  <p class="sub">Auckland Transport service alerts could not be loaded '
                   'just now. The <a href="/">live map</a> shows them when available.</p>')
        return out
    # Current = a fresh read with no error. A stale or errored payload is the
    # last copy we managed to get: its alerts may have ended and new ones may
    # be missing, so it can never support "no alerts right now"
    # (review t_35579c71).
    current = not alerts.get("stale") and not alerts.get("error")

    def hit(a: dict) -> bool:
        if station in (a.get("stations") or []):
            return True
        return any(str(r) == rt or str(r).startswith(rt + "-")
                   for r in (a.get("routes") or []) for rt in routes)

    now = [a for a in (alerts.get("now") or []) if isinstance(a, dict) and hit(a)]
    up = [a for a in (alerts.get("upcoming") or []) if isinstance(a, dict) and hit(a)][:n_up]
    if not now and not up:
        if current:
            out.append(f'  <p class="ok">No Auckland Transport service alerts for {scope} right now.</p>')
        else:
            out.append('  <p class="sub">Auckland Transport service alerts could not be '
                       'confirmed as current just now (the last copy this site has is out of '
                       f'date and lists none for {scope}). The '
                       '<a href="/">live map</a> shows them when available.</p>')
            return out
    else:
        out.append('  <ul class="alerts">')
        for a, label in [(x, "In force") for x in now] + [(x, "Coming up") for x in up]:
            head = str(a.get("header") or a.get("effect_detail") or "Service alert")
            desc = str(a.get("description") or "")
            if len(desc) > 280:
                desc = desc[:277].rstrip() + "…"
            cls = "warn" if label == "In force" else "sub"
            out.append(f'    <li class="{cls}"><strong>{label}:</strong> {_esc(head)}'
                       + (f'<br>{_esc(desc)}' if desc else '') + '</li>')
        out.append('  </ul>')
    out.append('  <p class="sub">From Auckland Transport&rsquo;s service alerts feed'
               + ('' if current else ' (<strong>an out-of-date copy</strong>: these may have '
                  'ended, and newer alerts may be missing)')
               + '. Rider reports are separate and listed below.</p>')
    return out


# City Rail Link stations, as Auckland Transport lists them on its CRL page
# (https://at.govt.nz/crl, "City Rail Link: Auckland's new network is open
# now", last updated 25/11/2026, read 2026-12-10). A source fact, not derived
# from GTFS -- but the copy that uses it only claims "a City Rail Link
# station" and that trains call here in the current timetable, which the
# page checks against the baked timetable before saying it. No opening date
# is claimed.
CRL_STATIONS = ("Waitemata", "Te Waihorotiu", "Karanga-a-Hape", "Maungawhau")
CRL_SOURCE = "https://at.govt.nz/crl"


def _crl_html(name: str, routes: list[str]) -> list[str]:
    if name not in CRL_STATIONS or not routes:
        return []
    others = [s for s in CRL_STATIONS if s != name]
    links = ", ".join(f'<a href="/station/{_esc(station_slug(s))}">{_esc(_disp(s))}</a>'
                      for s in others)
    return ['  <h2>City Rail Link</h2>',
            f'  <p>{_esc(_disp(name))} is one of the City Rail Link stations listed by '
            f'<a href="{CRL_SOURCE}" rel="noopener">Auckland Transport</a>, along with {links}. '
            'Trains call here in the current published timetable; the departures and '
            'timetables on this page are built from it.</p>']


_OMIT = object()


def station_page(station: dict, summary: dict, couples: dict, departures: list[dict] | None = None,
                 departure_source: str = "timetable", alerts=_OMIT,
                 cancellations_checked: bool = True, as_of=None) -> str:
    """`alerts` is the /api/alerts payload, None when it could not be read
    (rendered as "could not be loaded"), or omitted to leave the section out.
    `cancellations_checked` False makes a timetable board say AT's
    cancellation data could not be checked. `as_of` is when the departures
    were read (aware datetime or ISO); None means now."""
    name = station["name"]
    slug = station_slug(name)
    routes = _routes_at(name)
    geo_routes = live.GEO.get("routes") or {}
    display_name = DISPLAY_NAMES.get(name, name)
    rnames = [_route_display(r) for r in routes]
    line_links = sorted({(s_, LINES[s_]["name"]) for s_ in LINES if any(r in routes for r in LINES[s_]["routes"])})
    neighbours, wait_minutes = _station_facts(name, routes)

    body = ['  <div class="card">']
    body.append('    <p class="sub">Auckland train station' + (f' &middot; {_esc(", ".join(rnames))}' if rnames else '') + '</p>')
    intro = f"{display_name} is served by " + (", ".join(rnames) if rnames else "the Auckland rail timetable") + "."
    if wait_minutes is not None:
        intro += f" Scheduled trains take about {wait_minutes} minutes to Waitematā."
    body.append('    <p>' + _esc(intro) + ' What time is the next train? The departures below '
                'come from Auckland Transport&rsquo;s live departure board when it is available, '
                'showing delays, and otherwise from the timetable.</p>')
    body.append('    <a class="mapcta" href="/?station=' + _esc(slug) + '">Open live departures</a>')
    body.append('  </div>')
    body.extend(_departure_html(departures, departure_source, cancellations_checked,
                                as_of=as_of, live_href="/?station=" + slug,
                                text_href=f"/station/{slug}/next.txt"))
    if alerts is not _OMIT:
        body.extend(_alerts_html(alerts if isinstance(alerts, dict) else None, name, routes))

    if line_links:
        body.append('  <h2>Lines calling here</h2><ul class="cols">')
        for s_, n_ in line_links:
            body.append(f'    <li><a class="chip" href="/line/{_esc(s_)}">{_esc(n_)}</a></li>')
        body.append('  </ul>')
        tt_links = []
        for s_, n_ in line_links:
            e_ = _line_entry(s_)
            if not e_:
                continue
            for d_ in e_.get("dirs", []):
                if name in d_["names"] and e_["groups"]:
                    tt_links.append(
                        f'    <li><a class="chip" href="{_esc(line_tt_url(s_, d_, e_["groups"][0]))}">'
                        f'{_esc(n_)} to {_esc(_disp(d_["to"]))}</a></li>')
        if tt_links:
            body.append('  <h2>Timetables from this station</h2><ul class="cols">')
            body.extend(tt_links)
            body.append('  </ul>')
            body.append('  <p class="sub">Scheduled times by direction and day. '
                        '<a href="/timetables">All train and ferry timetables</a></p>')
    if neighbours:
        body.append('  <h2>Neighbouring stations</h2><ul class="cols">')
        for n_, routes_ in neighbours:
            body.append(f'    <li><a class="chip" href="/station/{_esc(station_slug(n_))}">{_esc(DISPLAY_NAMES.get(n_, n_))}</a> <span class="sub">({_esc(routes_)})</span></li>')
        body.append('  </ul>')
    if wait_minutes is not None and name != "Waitemata":
        body.append(f'  <p><strong>Journey to Waitematā:</strong> about {wait_minutes} minutes on scheduled services.</p>')
    body.extend(_crl_html(name, routes))
    near_t = _nearby(station["lat"], station["lon"], ferry_terminals())
    if near_t:
        body.append('  <h2>Ferry terminals nearby</h2><ul class="cols">')
        for t_, m_ in near_t:
            body.append(f'    <li><a class="chip" href="/terminal/{_esc(terminal_slug(t_["name"]))}">'
                        f'{_esc(terminal_names(t_["name"])[0])}</a> <span class="sub">(about '
                        f'{m_} m in a straight line)</span></li>')
        body.append('  </ul>')
        body.append('  <p class="sub">Distance is a straight line between the stop locations '
                    'in AT&rsquo;s timetable data, not a walking route.</p>')

    body.append(f'  <h2>{_esc(REPORTS_H2)}</h2>')
    body.extend(_report_html(summary))
    body.append('  <h2>Station index</h2>')
    body.append('  <p><a href="/">Browse all Auckland stations on the live map.</a></p>')

    breadcrumb_line = line_links[0] if line_links else None
    crumbs = [("Home", f"{SITE}/")]
    if breadcrumb_line:
        crumbs.append((breadcrumb_line[1], f"{SITE}/line/{breadcrumb_line[0]}"))
    crumbs.append((name, f"{SITE}/station/{slug}"))
    jsonld = (
        '<script type="application/ld+json">'
        + _json_obj({
            "@context": "https://schema.org", "@type": "TrainStation",
            "name": name + " Train Station",
            "url": f"{SITE}/station/{slug}",
            "address": {"@type": "PostalAddress", "addressLocality": "Auckland",
                        "addressCountry": "NZ"},
            "geo": {"@type": "GeoCoordinates", "latitude": float(station["lat"]),
                    "longitude": float(station["lon"])}
        })
        + '</script>' + _breadcrumb(crumbs)
    )
    title = _pick_title([f"{display_name} train times: next departures & delays | Hoki",
                         f"{display_name} train times & delays | Hoki",
                         f"{display_name} train times | Hoki"])
    desc = f"{display_name} train times: next departures and delays, {', '.join(rnames) if rnames else 'Auckland rail'} services, alerts"
    if wait_minutes is not None:
        desc += f", and about {wait_minutes} minutes to Waitematā"
    if len(desc) > 158:
        desc = f"{display_name} train times: next departures and delays, service alerts, timetables and live map"
    return _shell(
        title=title,
        desc=desc + ".",
        canonical=f"{SITE}/station/{slug}",
        h1=f"{name} Train Station",
        body="\n".join(body),
        jsonld=jsonld,
    )


def _ferry_departure_html(departures: list[dict] | None, board: dict | None = None,
                          vessel_positions: str | None = None,
                          live_href: str = "/", text_href: str | None = None) -> list[str]:
    """Same shape as _departure_html(), minus the live/timetable distinction.

    Ferries have no AT-live serviceinfo coverage measured yet (board.py's
    API is generic by stop_code, but every ferry terminal probed so far
    answers with the timetable fallback), so the board is labelled
    unconditionally as the published timetable rather than carrying a claim
    this code has not verified.

    `board` is journey.ferry_board()'s result. When it is "unavailable" the
    timetable cannot confirm which sailings run today, so NO rows are shown
    and the page says why -- the same verdict the JSON API and the map get.

    `vessel_positions` "stale": live vessel positions are out of date, so no
    row is marked "live vessel" and the page says so rather than implying no
    vessel is reporting (review t_e1046cd2 finding 3).
    """
    rows = ['  <h2>Next departures</h2>']
    rows.extend(_asof_html((board or {}).get("now"), live_href, "open the live map",
                           text_href=text_href))
    if board and board.get("status") == "unavailable":
        rows.append('  <p class="warn">' + _esc(board.get("note") or "")
                    + ' So no sailing times are shown here. Check with the '
                    'operator or Auckland Transport before you travel; the '
                    '<a href="/">live map</a> shows vessels that are actually running.</p>')
        return rows
    rows.append('  <p class="sub">Showing the next sailings from the published timetable '
                'for today&rsquo;s service.'
                + (' Live vessel positions are out of date right now, so no sailing is '
                   'marked as a live vessel.' if vessel_positions == "stale" else '')
                + '</p>')
    if not departures:
        rows.append('  <p>No sailings are scheduled to leave here in the next two hours.</p>')
        return rows
    rows.append('  <ul class="cols">')
    for d in departures[:6]:
        bits = [_esc(str(d.get("dep") or "")), _esc(str(d.get("dest") or "the listed destination"))]
        if d.get("route"):
            # The GTFS route code (HMB, DEV) means nothing to a rider; show the
            # route's own timetable name when the baked timetable knows it.
            hit = tt.ferry_by_code(str(d["route"]))
            bits.append(_esc(hit[1]["name"] if hit else str(d["route"])))
        if d.get("pier"):
            bits.append(_esc(str(d["pier"])))
        if d.get("live"):
            bits.append("live vessel")
        rows.append('    <li><strong>' + ' · '.join(bits) + '</strong></li>')
    rows.append('  </ul>')
    return rows


TERMINAL_FOOTER = ("Sailing times on this page are scheduled times from Auckland Transport&rsquo;s "
                   "published timetable; &ldquo;live vessel&rdquo; means a vessel is reporting a "
                   "recent, timestamped position for that sailing. Ferries can run early, late or not at all &mdash; "
                   "the <a href=\"/\">live map</a> shows where they actually are.")


def _sailings_html(sailings: list[dict], terms_by_code: dict, stale: bool) -> list[str]:
    out = ['  <h2>Scheduled sailings from here</h2>']
    if stale:
        out.append(_stale_html())
        return out
    out.append('  <p class="sub">Sailings you can board here, counted from the published '
               'timetable on a typical day of each kind. Public holidays and special dates can '
               'differ; each route&rsquo;s timetable page lists them.</p>')
    for s in sailings:
        e = s["route"]
        agency = e.get("agency") or ""
        out.append(f'  <h3><a href="{_esc(ferry_url(e))}">{_esc(e["name"])}</a>'
                   + (f' <span class="sub">&middot; {_esc(agency)}</span>' if agency else '')
                   + '</h3>')
        out.append('  <table class="sum"><thead><tr><th scope="col">Days</th>'
                   '<th scope="col">Sailings from here</th><th scope="col">First</th>'
                   '<th scope="col">Last</th><th scope="col">Calls at</th></tr></thead><tbody>')
        for g in s["groups"]:
            stops = []
            for code, nm in g["dests"]:
                t = terms_by_code.get(code)
                stops.append(f'<a href="/terminal/{_esc(terminal_slug(t["name"]))}">{_esc(nm)}</a>'
                             if t else _esc(nm))
            out.append(f'<tr><td>{_esc(g["g"]["label"])}</td><td>{g["n"]}</td>'
                       f'<td>{tt.fmt(g["first"])}</td><td>{tt.fmt(g["last"])}</td>'
                       f'<td>{", ".join(stops)}</td></tr>')
        out.append('  </tbody></table>')
    return out


def terminal_page(terminal: dict, departures: list[dict] | None = None,
                  board: dict | None = None, vessel_positions: str | None = None) -> str:
    """`board` is the journey.ferry_board() result the rows came from. Its
    captured time decides "today" for the whole page, so the board and the
    timetable/expiry notes can never disagree about the date.
    `vessel_positions` is server._mark_ferry_live()'s status for the same rows."""
    name = terminal["name"]
    slug = terminal_slug(name)
    code = terminal.get("code")
    disp, place = terminal_names(name)
    n_piers = len(terminal.get("piers") or [])
    terms_by_code = {t["code"]: t for t in ferry_terminals()}
    sailings, arrivals_from = _terminal_sailings(code) if tt.data() else ([], [])
    today = _today()
    if board and board.get("now"):
        from datetime import datetime as _dt
        today = _dt.fromisoformat(board["now"]).date()
    stale = bool(tt.data()) and tt.is_stale(today)

    # Facts for the intro and the description, all from the timetable.
    agencies: list[str] = []
    dest_names: list[str] = []
    for s in sailings:
        a = s["route"].get("agency")
        if a and a not in agencies:
            agencies.append(a)
        for g in s["groups"]:
            for _c, nm in g["dests"]:
                if nm not in dest_names:
                    dest_names.append(nm)

    def _join(xs: list[str]) -> str:
        return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]

    body = ['  <div class="card">']
    sub = "Auckland ferry terminal" + (f" &middot; {n_piers} pier{'s' if n_piers != 1 else ''}" if n_piers else "")
    if disp != name:
        sub += f" &middot; AT stop name: {_esc(name)}"
    body.append(f'    <p class="sub">{sub}</p>')
    if dest_names:
        intro = (f"{disp} has scheduled ferry sailings to {_join(dest_names)}"
                 + (f", run by {_join(agencies)}" if agencies else "") + ". ")
    elif arrivals_from:
        intro = (f"The published timetable this page is built from lists sailings arriving at "
                 f"{disp} from {_join([n for _c, n in arrivals_from])}, but no departures from "
                 "here. ")
    else:
        intro = f"{disp} is an Auckland ferry terminal. "
    body.append('    <p>' + _esc(intro) + ('The next sailings, and a summary of every route from '
                'here, are below from the published Auckland Transport timetable.</p>'
                if sailings else 'Any next sailings are below, from the published Auckland '
                'Transport timetable.</p>'))
    body.append('    <a class="mapcta" href="/?ferry=' + _esc(slug) + '">Open the live map</a>')
    body.append('  </div>')
    body.extend(_ferry_departure_html(departures, board, vessel_positions,
                                      live_href="/?ferry=" + slug,
                                      text_href=f"/terminal/{slug}/next.txt"))
    # No "today is unusual" caveat is needed any more: the board decides each
    # trip from its exact GTFS service dates, and when it cannot it shows no
    # rows at all (journey.ferry_board).

    if sailings:
        body.extend(_sailings_html(sailings, terms_by_code, stale))

    routes_here = [(c, e) for c, e in tt.ferry_routes()
                   if any(code in d.get("slots", []) for d in e.get("dirs") or [])]
    if routes_here:
        body.append('  <h2>Ferry timetables from here</h2><ul class="cols">')
        for _c, e in routes_here:
            body.append(f'    <li><a class="chip" href="{_esc(ferry_url(e))}">{_esc(e["name"])}</a></li>')
        body.append('  </ul>')
        body.append('  <p class="sub">Scheduled sailings by direction and day. '
                    '<a href="/timetables">All train and ferry timetables</a></p>')

    near = _nearby(terminal["lat"], terminal["lon"], stations())
    if near:
        body.append('  <h2>Train stations nearby</h2><ul class="cols">')
        for st, m in near:
            body.append(f'    <li><a class="chip" href="/station/{_esc(station_slug(st["name"]))}">'
                        f'{_esc(_disp(st["name"]))}</a> <span class="sub">(about {m} m in a '
                        'straight line)</span></li>')
        body.append('  </ul>')
        body.append('  <p class="sub">Distance is a straight line between the stop locations '
                    'in AT&rsquo;s timetable data, not a walking route.</p>')

    body.append('  <h2>Ferry terminal index</h2>')
    body.append('  <p><a href="/timetables#ferry-terminals">All Auckland ferry terminals</a> '
                '&middot; <a href="/">Ferries on the live map</a></p>')

    crumbs = [("Home", f"{SITE}/"), ("Timetables", f"{SITE}/timetables"),
              (disp, f"{SITE}/terminal/{slug}")]
    place_ld = {
        # BoatTerminal is a schema.org CivicStructure subtype (a Place).
        "@context": "https://schema.org", "@type": "BoatTerminal",
        "name": disp,
        "url": f"{SITE}/terminal/{slug}",
        "address": {"@type": "PostalAddress", "addressLocality": "Auckland",
                    "addressCountry": "NZ"},
        "geo": {"@type": "GeoCoordinates", "latitude": float(terminal["lat"]),
                "longitude": float(terminal["lon"])},
    }
    if disp != name:
        place_ld["alternateName"] = name
    jsonld = ('<script type="application/ld+json">' + _json_obj(place_ld) + '</script>'
              + _breadcrumb(crumbs))
    title = _pick_title([f"{disp}: ferry times & timetable | Hoki",
                         f"{disp}: ferry times | Hoki",
                         f"{place} ferry times | Hoki"])
    if len(dest_names) > 3:
        to = f" to {len(dest_names)} places including {dest_names[0]} and {dest_names[1]}"
    else:
        to = f" to {_join(dest_names)}" if dest_names else ""
    desc = _pick_desc([
        f"Ferry times at {disp}: next sailings{to}, first and last sailings by day "
        "from the Auckland Transport timetable, and the live map.",
        f"Ferry times at {disp}: next sailings{to}, timetable and live map.",
        f"Ferry times at {disp}: next sailings and timetable.",
    ])
    return _shell(
        title=title,
        desc=desc,
        canonical=f"{SITE}/terminal/{slug}",
        h1=disp,
        body="\n".join(body),
        jsonld=jsonld,
        footer=TERMINAL_FOOTER,
    )


def line_page(slug: str, summary: dict, couples: dict) -> str:
    meta = LINES[slug]
    name = meta["name"]
    sts = _line_stations(meta["routes"])
    core = [n for n, is_core in sts if is_core]
    branch = [n for n, is_core in sts if not is_core]

    body = ['  <div class="card">']
    body.append(f'    <p class="sub">Auckland rail &middot; {len(sts)} stations</p>')
    if meta.get("at_name"):
        # AT renamed the lines when the City Rail Link opened (at.govt.nz/crl,
        # read 2026-12-10). The URL and page name are unchanged; the current
        # name is stated so a search for it lands somewhere that says so.
        body.append(f'    <p>Auckland Transport now calls this the <strong>{_esc(meta["at_name"])}'
                    f'</strong>{_esc(meta.get("at_note") or "")}.</p>')
    body.append('    <p>Timetables for each direction and day, and every timetable station '
                'served by this route, with links to station departures and the live map. '
                'Station membership is derived from the baked Auckland Transport timetable; '
                'occasional services are listed separately where the data shows a branch.</p>')
    body.append('    <a class="mapcta" href="/">Open the live map</a>')
    body.append('  </div>')
    body.extend(_line_tt_section(slug))

    def chips(names: list[str]) -> list[str]:
        rows = ['  <ul class="cols">']
        for n_ in names:
            rows.append(f'    <li><a class="chip" href="/station/{_esc(station_slug(n_))}">'
                        f'{_esc(n_)}</a></li>')
        rows.append('  </ul>')
        return rows

    body.append('  <h2>Stations on this line</h2>')
    body.extend(chips(core))
    if branch:
        # Named separately, not merged: these are real stations on the route
        # but not every service reaches them (branches, short-turns and peak
        # extensions). Listing them beside the core would promise a train
        # that mostly is not coming.
        body.append('  <h2>Served by some services</h2>')
        body.extend(chips(branch))

    body.append(f'  <h2>{_esc(REPORTS_H2)}</h2>')
    body.extend(_report_html(summary))

    body.append('  <h2>Other lines</h2>')
    body.append('  <ul class="cols">')
    for s_ in LINES:
        if s_ == slug:
            continue
        body.append(f'    <li><a class="chip" href="/line/{_esc(s_)}">'
                    f'{_esc(LINES[s_]["name"])}</a></li>')
    body.append('  </ul>')
    body.append('  <p><a href="/timetables">All train and ferry timetables</a></p>')

    aka = f" (AT's {meta['at_name']})" if meta.get("at_name") else ""
    return _shell(
        title=f"{name} — timetables, stations & live map",
        desc=_pick_desc([
            f"Auckland {name}{aka}: timetables by direction and day, every station, "
            "departures, and rider carriage reports for this route.",
            f"Auckland {name}: timetables by direction and day, every station, "
            "departures, and rider carriage reports for this route."]),
        canonical=f"{SITE}/line/{slug}",
        h1=name,
        body="\n".join(body),
        jsonld=_breadcrumb([("Home", f"{SITE}/"),
                           (name, f"{SITE}/line/{slug}")]),
    )


# --------------------------------------------------------------- timetables
#
# Pages built from output/timetables.json (baked at image build time; see
# src/timetable_build.py). Three kinds:
#
#   /timetables                                  hub: every line and route
#   /line/{line}/timetable/{direction}/{days}    one rail grid per page
#   /ferry/{route}                               all of a route on one page
#
# WHY RAIL IS SPLIT AND FERRY IS NOT (measured on the 2026-12 feed): one rail
# direction x day group is up to 104 trains x 27 stations, about 2,800 cells
# and 60 KB of HTML. All eight of a line's grids on /line/{slug} would be
# about 0.5 MB -- too heavy for the phone this is read on, and a station
# list page buried under it. So the line page links to one page per
# direction and day group, each with its own canonical URL and its own title
# (they are genuinely different tables, not duplicates). A ferry route is 2-5
# stops; its busiest (Devonport) is ~770 cells in total, so the whole route
# fits one page with anchors per direction and day.
#
# HONESTY: every page says these are SCHEDULED times from AT's GTFS, names
# the version and validity dates, links the live map for real time, lists
# upcoming dates that do not follow the usual pattern, and stops showing
# times once the schedule it was built from has expired.

LINE_OF_ROUTE = {r: slug for slug, m in LINES.items() for r in m["routes"]}


def _today():
    # Auckland civil date, daylight saving included (journey.AKL), not the
    # fixed UTC+13 of live.NZ, which is an hour fast all winter.
    return journey.akl_now().date()


def _disp(name: str) -> str:
    return DISPLAY_NAMES.get(name, name)


def _line_entry(slug: str) -> dict | None:
    meta = LINES.get(slug)
    return tt.rail(meta["routes"][0]) if meta else None


def line_tt_url(slug: str, d: dict, g: dict) -> str:
    return f"/line/{slug}/timetable/{d['slug']}/{g['slug']}"


def ferry_url(e: dict, d: dict | None = None, g: dict | None = None) -> str:
    base = f"/ferry/{e['slug']}"
    return base + (f"#{d['slug']}-{g['slug']}" if d and g else "")


def _source_html() -> str:
    data = tt.data()
    return ('  <p class="sub">Timetable from AT GTFS version <code style="word-break:break-all">'
            f'{_esc(data.get("version") or "unknown")}</code>, valid '
            f'{_esc(tt.nice_date(data.get("feed_start") or ""))} &ndash; '
            f'{_esc(tt.nice_date(data.get("feed_end") or ""))}. <strong>Scheduled times '
            'only, not real-time</strong>: for live positions and delays open the '
            '<a href="/">live map</a>.</p>')


def _stale_html() -> str:
    data = tt.data()
    return ('  <div class="warn"><strong>This timetable may be out of date.</strong> '
            'It was built from Auckland Transport&rsquo;s schedule valid until '
            f'{_esc(tt.nice_date(data.get("feed_end") or ""))}, and this site has not '
            'been rebuilt since, so times are not shown here. Use the '
            '<a href="/">live map</a> and station departure boards instead.</div>')


def _unavailable_html() -> str:
    return ('  <p class="warn">Timetables are not available in this build of the site. '
            'The <a href="/">live map</a> and station departure boards still work.</p>')


TT_FOOTER = ("Scheduled times from Auckland Transport&rsquo;s published GTFS timetable. "
             "Trains and ferries can run early, late or not at all &mdash; the "
             "<a href=\"/\">live map</a> shows where they actually are.")


def _days_none(e: dict) -> list[int]:
    used = {d for g in e.get("groups") or [] for d in g["days"]}
    return [d for d in range(7) if d not in used]


def _exceptions_html(e: dict, g: dict, link) -> list[str]:
    """Upcoming dates on this group's days that run something else, and
    dates on other days that run this group's timetable."""
    today = _today()
    by_slug = {x["slug"]: x for x in e.get("groups") or []}
    exc = tt.upcoming_exceptions(e, today, g["days"])
    out = []
    if exc:
        bits = []
        for iso, same in exc[:12]:
            when = _esc(tt.nice_date(iso, year=False))
            if same in by_slug:
                bits.append(f'{when} (runs the <a href="{_esc(link(by_slug[same]))}">'
                            f'{_esc(by_slug[same]["label"])}</a> timetable)')
            elif same == "none":
                bits.append(f"{when} (no services)")
            else:
                bits.append(f"{when} (a different timetable)")
        more = f" and {len(exc) - 12} more" if len(exc) > 12 else ""
        out.append(f'  <p class="warn">Not the usual {_esc(g["label"])} timetable on: '
                   + "; ".join(bits) + more + '. Check the live departure board on '
                   'those days.</p>')
    also = [iso for iso in tt.also_used_on(e, g["slug"], today)
            if tt.parse(iso) and tt.parse(iso).weekday() not in g["days"]]
    if also:
        out.append('  <p class="sub">This timetable also runs on '
                   + ", ".join(_esc(tt.nice_date(i, year=False)) for i in also[:12])
                   + ("" if len(also) <= 12 else f" and {len(also) - 12} more")
                   + '.</p>')
    if e.get("minor_variants"):
        out.append('  <p class="sub">On some days AT moves individual stops by a minute '
                   'or two; the departure board has each day&rsquo;s own times.</p>')
    return out


def _grid_html(d: dict, gi: int, kind: str, caption: str) -> str:
    rows = tt.rows(d, gi)
    many = len(d["slots"]) > 4
    head = []
    if kind == "rail":
        known = {station_slug(s["name"]) for s in stations()}
        for n in d["names"]:
            sl = station_slug(n)
            label = _esc(_disp(n))
            head.append(f'<th scope="col"><a href="/station/{_esc(sl)}">{label}</a></th>'
                        if sl in known else f'<th scope="col">{label}</th>')
    else:
        terms = {t["code"]: t for t in ferry_terminals()}
        for code, n in zip(d["slots"], d["names"]):
            t = terms.get(code)
            head.append(f'<th scope="col"><a href="/terminal/{_esc(terminal_slug(t["name"]))}">'
                        f'{_esc(n)}</a></th>' if t else f'<th scope="col">{_esc(n)}</th>')
    body = []
    prev_h = None
    for r in rows:
        # A firmer rule where the first time in the row enters a new hour.
        first = next((m for m in r if m is not None), None)
        h = None if first is None else (first // 60) % 24
        cls = ' class="hr"' if body and h is not None and h != prev_h else ''
        prev_h = h if h is not None else prev_h
        body.append(f"<tr{cls}>" + "".join(
            '<td class="x">&ndash;</td>' if m is None else f"<td>{tt.fmt(m)}</td>"
            for m in r) + "</tr>")
    return (f'  <div class="ttwrap" tabindex="0" role="region" aria-label="{_esc(caption)}">'
            f'<table class="tt{" many" if many else ""}"><caption class="sr">{_esc(caption)}'
            '. A dash means the service does not stop there.</caption>'
            f'<thead><tr>{"".join(head)}</tr></thead><tbody>\n'
            + "\n".join(body) + "\n</tbody></table></div>\n"
            '  <p class="sub">Times are departures (arrival at the last stop). '
            '&ndash; = does not stop. Scroll sideways for more stops.</p>')


def _starts(d: dict, gi: int) -> tuple[int, int | None, int | None]:
    rows = tt.rows(d, gi)
    starts = [next(m for m in r if m is not None) for r in rows]
    return len(rows), (min(starts) if starts else None), (max(starts) if starts else None)


def _webpage_ld(name: str, url: str, desc: str, items: list[tuple[str, str]],
                list_name: str) -> str:
    """WebPage + ItemList (all real schema.org types/properties: WebPage,
    ItemList, ListItem, WebSite; name/url/description/isPartOf/dateModified/
    mainEntity/itemListElement/position/numberOfItems)."""
    page = {"@context": "https://schema.org", "@type": "WebPage",
            "name": name, "url": url, "description": desc, "inLanguage": "en-NZ",
            "isPartOf": {"@type": "WebSite", "name": "Hoki Trains", "url": f"{SITE}/"}}
    built = tt.data().get("built")
    if built:
        page["dateModified"] = built
    if items:
        page["mainEntity"] = {
            "@type": "ItemList", "name": list_name, "numberOfItems": len(items),
            "itemListElement": [{"@type": "ListItem", "position": i, "name": n, "url": u}
                                for i, (n, u) in enumerate(items, 1)]}
    return '<script type="application/ld+json">' + _json_obj(page) + '</script>'


def _pick_title(cands: list[str]) -> str:
    return next((c for c in cands if len(c) < 60), cands[-1][:59])


def _pick_desc(cands: list[str]) -> str:
    return next((c for c in cands if len(c) < 160), cands[-1][:159])


def line_timetable_page(slug: str, dir_slug: str, day_slug: str) -> str | None:
    meta = LINES.get(slug)
    e = _line_entry(slug)
    if not meta or not e:
        return None
    d = tt.dir_by_slug(e, dir_slug)
    gi = tt.group_index(e, day_slug)
    if d is None or gi is None:
        return None
    g = e["groups"][gi]
    line = meta["name"]
    frm, to = _disp(d["from"]), _disp(d["to"])
    n, first, last = _starts(d, gi)
    stale = tt.is_stale(_today())
    url = f"{SITE}{line_tt_url(slug, d, g)}"

    title = _pick_title([
        f"{line} timetable to {to}, {g['label']} | Hoki",
        f"{frm} to {to} trains, {g['label']} | Hoki",
        f"Trains to {to}, {g['label']} timetable | Hoki",
    ])
    span = f" from {tt.fmt(first)} to {tt.fmt(last)}" if first is not None else ""
    desc = _pick_desc([
        f"{line} timetable from {frm} to {to}, {g['long']}: {n} scheduled trains{span}, "
        "every station. From Auckland Transport's GTFS.",
        f"{line} timetable, {frm} to {to}, {g['long']}: {n} scheduled trains{span}.",
        f"{line} train timetable to {to}, {g['label']}.",
    ])

    body = ['  <div class="card">']
    body.append(f'    <p class="sub">Auckland train timetable &middot; {_esc(line)}</p>')
    body.append(f'    <p>Scheduled departure times for {_esc(line)} trains from '
                f'{_esc(frm)} to {_esc(to)} on <strong>{_esc(g["long"])}</strong>: '
                f'{n} train{"s" if n != 1 else ""}'
                + (f', the first leaving at {tt.fmt(first)} and the last at {tt.fmt(last)}'
                   if first is not None else '') + '.</p>')
    body.append(_source_html())
    body.append(f'    <a class="mapcta" href="/">Live map &mdash; real-time trains</a>')
    body.append('  </div>')

    body.append('  <h2>Direction</h2><ul class="cols">')
    for od in e["dirs"]:
        cur = ' aria-current="page"' if od is d else ''
        body.append(f'    <li><a class="chip"{cur} href="{_esc(line_tt_url(slug, od, g))}">'
                    f'{_esc(_disp(od["from"]))} &rarr; {_esc(_disp(od["to"]))}</a></li>')
    body.append('  </ul>')
    body.append('  <h2>Days</h2><ul class="cols">')
    for og in e["groups"]:
        cur = ' aria-current="page"' if og is g else ''
        body.append(f'    <li><a class="chip"{cur} href="{_esc(line_tt_url(slug, d, og))}">'
                    f'{_esc(og["label"])}</a></li>')
    body.append('  </ul>')
    none = _days_none(e)
    if none:
        body.append('  <p class="sub">No trains on '
                    + _esc(", ".join(tt.DAY_LONG[x] for x in none)) + '.</p>')

    body.append(f'  <h2>{_esc(frm)} to {_esc(to)} &middot; {_esc(g["label"])}</h2>')
    body.extend(_exceptions_html(e, g, lambda og: line_tt_url(slug, d, og)))
    if stale:
        body.append(_stale_html())
    else:
        body.append(_grid_html(d, gi, "rail",
                               f"{line}, {frm} to {to}, {g['long']}: scheduled times"))

    body.append('  <h2>More</h2>')
    body.append(f'  <p><a href="/line/{_esc(slug)}">{_esc(line)}: stations and other '
                'timetables</a> &middot; <a href="/timetables">All train and ferry '
                'timetables</a></p>')

    known = {station_slug(s["name"]) for s in stations()}
    items = [(_disp(n), f"{SITE}/station/{station_slug(n)}") for n in d["names"]
             if station_slug(n) in known]
    seen: set[str] = set()
    items = [x for x in items if not (x[1] in seen or seen.add(x[1]))]
    jsonld = (_webpage_ld(f"{line} timetable: {frm} to {to}, {g['label']}", url, desc,
                          items, f"Stations, {frm} to {to}")
              + _breadcrumb([("Home", f"{SITE}/"), ("Timetables", f"{SITE}/timetables"),
                             (line, f"{SITE}/line/{slug}"),
                             (f"{frm} to {to}, {g['label']}", url)]))
    return _shell(title=title, desc=desc, canonical=url,
                  h1=f"{line} timetable: {frm} to {to}",
                  body="\n".join(body), jsonld=jsonld, footer=TT_FOOTER)


def _line_tt_section(slug: str) -> list[str]:
    e = _line_entry(slug)
    out = ['  <h2 id="timetables">Timetables</h2>']
    if not e:
        out.append(_unavailable_html())
        return out
    for d in e["dirs"]:
        out.append(f'  <p><strong>{_esc(_disp(d["from"]))} &rarr; {_esc(_disp(d["to"]))}</strong></p>')
        out.append('  <ul class="cols">')
        for g in e["groups"]:
            out.append(f'    <li><a class="chip" href="{_esc(line_tt_url(slug, d, g))}">'
                       f'{_esc(g["label"])}</a></li>')
        out.append('  </ul>')
    out.append(_source_html())
    return out


def ferry_page(code: str, e: dict) -> str:
    name = e["name"]
    agency = e.get("agency") or ""
    stale = tt.is_stale(_today())
    url = f"{SITE}{ferry_url(e)}"
    labels = ", ".join(g["label"] for g in e["groups"])
    title = _pick_title([f"{name} ferry timetable | Hoki", f"{name} ferry times | Hoki",
                         f"{name} | Hoki"])
    desc = _pick_desc([
        f"{name} ferry timetable{' (' + agency + ')' if agency else ''}: scheduled "
        f"sailings for {labels}, every stop. From Auckland Transport's GTFS; live map for real time.",
        f"{name} ferry timetable: scheduled sailings for {labels}, from Auckland Transport's GTFS.",
        f"{name} ferry timetable from Auckland Transport's GTFS.",
    ])
    terms = {t["code"]: t for t in ferry_terminals()}
    codes: list[str] = []
    for d in e["dirs"]:
        for c in d["slots"]:
            if c not in codes:
                codes.append(c)

    body = ['  <div class="card">']
    body.append('    <p class="sub">Auckland ferry timetable'
                + (f' &middot; operated by {_esc(agency)}' if agency else '') + '</p>')
    body.append(f'    <p>Scheduled sailings for the {_esc(name)} ferry, by direction and '
                f'day: {_esc(labels)}.</p>')
    body.append(_source_html())
    body.append('    <a class="mapcta" href="/">Live map &mdash; real-time ferries</a>')
    body.append('  </div>')
    body.append('  <h2>Terminals</h2><ul class="cols">')
    for c in codes:
        t = terms.get(c)
        nm = next((n for d in e["dirs"] for k, n in zip(d["slots"], d["names"]) if k == c), c)
        body.append(f'    <li><a class="chip" href="/terminal/{_esc(terminal_slug(t["name"]))}">'
                    f'{_esc(nm)}</a></li>' if t else f'    <li>{_esc(nm)}</li>')
    body.append('  </ul>')
    none = _days_none(e)
    if none:
        body.append('  <p class="sub">No sailings on '
                    + _esc(", ".join(tt.DAY_LONG[x] for x in none)) + '.</p>')
    if stale:
        body.append(_stale_html())

    for d in e["dirs"]:
        frm, to = d["from"], d["to"]
        body.append(f'  <h2 id="{_esc(d["slug"])}">{_esc(frm)} to {_esc(to)}</h2>')
        body.append('  <ul class="cols">')
        for g in e["groups"]:
            body.append(f'    <li><a class="chip" href="#{_esc(d["slug"])}-{_esc(g["slug"])}">'
                        f'{_esc(g["label"])}</a></li>')
        body.append('  </ul>')
        for gi, g in enumerate(e["groups"]):
            n, first, last = _starts(d, gi)
            body.append(f'  <h3 id="{_esc(d["slug"])}-{_esc(g["slug"])}">{_esc(g["label"])}: '
                        f'{n} sailing{"s" if n != 1 else ""}</h3>')
            if n == 0:
                body.append(f'  <p class="sub">No sailings from {_esc(frm)} on these days.</p>')
                continue
            body.extend(_exceptions_html(e, g, lambda og, d=d: ferry_url(e, d, og)))
            if not stale:
                body.append(_grid_html(d, gi, "ferry",
                                       f"{name} ferry, {frm} to {to}, {g['long']}: scheduled times"))

    body.append('  <h2>More</h2>')
    body.append('  <p><a href="/timetables">All train and ferry timetables</a></p>')
    items = [(next((n for d in e["dirs"] for k, n in zip(d["slots"], d["names"]) if k == c), c),
              f"{SITE}/terminal/{terminal_slug(terms[c]['name'])}") for c in codes if c in terms]
    jsonld = (_webpage_ld(f"{name} ferry timetable", url, desc, items, f"{name} ferry terminals")
              + _breadcrumb([("Home", f"{SITE}/"), ("Timetables", f"{SITE}/timetables"),
                             (f"{name} ferry", url)]))
    return _shell(title=title, desc=desc, canonical=url, h1=f"{name} ferry timetable",
                  body="\n".join(body), jsonld=jsonld, footer=TT_FOOTER)


def timetables_index() -> str:
    url = f"{SITE}/timetables"
    title = "Auckland train and ferry timetables | Hoki"
    desc = ("Scheduled timetables for every Auckland train line and ferry route, by "
            "direction and day, from Auckland Transport's published GTFS data.")
    body = ['  <div class="card">',
            '    <p>Every Auckland train line and ferry route, by direction and day of the '
            'week. Pick a line or route below.</p>']
    items: list[tuple[str, str]] = []
    if tt.data():
        body.append(_source_html())
    body.append('    <p><a href="/stations">Every train station and ferry terminal, A&ndash;Z</a></p>')
    body.append('    <a class="mapcta" href="/">Open the live map</a>')
    body.append('  </div>')
    if not tt.data():
        body.append(_unavailable_html())
    if tt.data() and tt.is_stale(_today()):
        body.append(_stale_html())
    body.append('  <h2 id="trains">Trains</h2>')
    for slug, meta in LINES.items():
        e = _line_entry(slug)
        body.append(f'  <h3><a href="/line/{_esc(slug)}">{_esc(meta["name"])}</a></h3>')
        if not e:
            body.append('  <p class="sub">No timetable in this build.</p>')
            continue
        for d in e["dirs"]:
            body.append(f'  <p class="sub">{_esc(_disp(d["from"]))} &rarr; {_esc(_disp(d["to"]))}</p>')
            body.append('  <ul class="cols">')
            for g in e["groups"]:
                body.append(f'    <li><a class="chip" href="{_esc(line_tt_url(slug, d, g))}">'
                            f'{_esc(g["label"])}</a></li>')
                items.append((f"{meta['name']}: {_disp(d['from'])} to {_disp(d['to'])}, {g['label']}",
                               f"{SITE}{line_tt_url(slug, d, g)}"))
            body.append('  </ul>')
    body.append('  <h2 id="ferries">Ferries</h2>')
    routes = tt.ferry_routes()
    if routes:
        body.append('  <ul class="cols">')
        for _code, e in routes:
            body.append(f'    <li><a class="chip" href="{_esc(ferry_url(e))}">{_esc(e["name"])}</a></li>')
            items.append((f"{e['name']} ferry", f"{SITE}{ferry_url(e)}"))
        body.append('  </ul>')
    else:
        body.append('  <p class="sub">No ferry timetables in this build.</p>')
    terms = ferry_terminals()
    if terms:
        # The crawlable index of terminal pages. Before this, the only links
        # into /terminal/* were the grid headers on ferry route pages; the
        # terminal pages' own "index" link pointed at the JS map.
        body.append('  <h2 id="ferry-terminals">Ferry terminals</h2>')
        body.append('  <p class="sub">Next sailings and the routes serving each terminal.</p>')
        body.append('  <ul class="cols">')
        for t in sorted(terms, key=lambda t: terminal_names(t["name"])[0]):
            body.append(f'    <li><a class="chip" href="/terminal/{_esc(terminal_slug(t["name"]))}">'
                        f'{_esc(terminal_names(t["name"])[0])}</a></li>')
        body.append('  </ul>')
    crl = [s for s in CRL_STATIONS if station_by_slug(station_slug(s)) and _routes_at(s)]
    if crl:
        body.append('  <h2 id="city-rail-link">City Rail Link stations</h2>')
        body.append(f'  <p>Auckland Transport lists these as the <a href="{CRL_SOURCE}" '
                    'rel="noopener">City Rail Link</a> stations. Each station page has the next '
                    'departures (live from Auckland Transport when available) and timetables:</p>')
        body.append('  <ul class="cols">')
        for s in crl:
            body.append(f'    <li><a class="chip" href="/station/{_esc(station_slug(s))}">'
                        f'{_esc(_disp(s))}</a></li>')
        body.append('  </ul>')
    jsonld = (_webpage_ld("Auckland train and ferry timetables", url, desc, items,
                          "Auckland train and ferry timetables")
              + _breadcrumb([("Home", f"{SITE}/"), ("Timetables", url)]))
    return _shell(title=title, desc=desc, canonical=url,
                  h1="Auckland train and ferry timetables", body="\n".join(body),
                  jsonld=jsonld, footer=TT_FOOTER)


def stations_index() -> str:
    """/stations: every train station A-Z with the lines calling there, then
    every ferry terminal. The one crawlable page that links all station and
    terminal pages; before it a station was only reachable through its line.
    Line membership comes from the baked timetable (_routes_at), as on the
    station pages, so it cannot drift from them."""
    url = f"{SITE}/stations"
    sts = sorted(stations(), key=lambda s_: _disp(s_["name"]).lower())
    terms = sorted(ferry_terminals(), key=lambda t: terminal_names(t["name"])[0])
    title = "Auckland train stations and ferry terminals | Hoki"
    desc = (f"All {len(sts)} Auckland train stations A–Z with the lines that serve them, "
            f"plus {len(terms)} ferry terminals. Next departures and timetables for each.")
    body = ['  <div class="card">',
            f'    <p>All {len(sts)} Auckland train stations, A&ndash;Z, with the lines that '
            'call there. Each station page has the next departures (live from Auckland '
            'Transport when available), timetables and the stations nearby.</p>',
            '    <a class="mapcta" href="/">Open the live map</a>',
            '  </div>',
            '  <h2 id="train-stations">Train stations</h2>',
            '  <table class="sum"><thead><tr><th scope="col">Station</th>'
            '<th scope="col">Lines</th></tr></thead><tbody>']
    items: list[tuple[str, str]] = []
    for st in sts:
        slug = station_slug(st["name"])
        lines = sorted({LINE_OF_ROUTE[r] for r in _routes_at(st["name"]) if r in LINE_OF_ROUTE},
                       key=lambda l_: LINES[l_]["name"])
        cell = ", ".join(f'<a href="/line/{_esc(l_)}">{_esc(LINES[l_]["name"])}</a>' for l_ in lines)
        body.append(f'    <tr><td><a href="/station/{_esc(slug)}">{_esc(_disp(st["name"]))}</a></td>'
                    f'<td>{cell or "&ndash;"}</td></tr>')
        items.append((f"{_disp(st['name'])} station", f"{SITE}/station/{slug}"))
    body.append('  </tbody></table>')
    if terms:
        body.append('  <h2 id="ferry-terminals">Ferry terminals</h2>')
        body.append('  <p class="sub">Next sailings and the routes serving each terminal. '
                    '<a href="/timetables#ferries">Ferry timetables</a>.</p>')
        body.append('  <ul class="cols">')
        for t in terms:
            name = terminal_names(t["name"])[0]
            body.append(f'    <li><a class="chip" href="/terminal/{_esc(terminal_slug(t["name"]))}">'
                        f'{_esc(name)}</a></li>')
            items.append((name, f"{SITE}/terminal/{terminal_slug(t['name'])}"))
        body.append('  </ul>')
    body.append('  <h2>Lines</h2>')
    body.append('  <ul class="cols">')
    for s_, meta in LINES.items():
        body.append(f'    <li><a class="chip" href="/line/{_esc(s_)}">{_esc(meta["name"])}</a></li>')
    body.append('  </ul>')
    jsonld = (_webpage_ld("Auckland train stations and ferry terminals", url, desc, items,
                          "Auckland train stations and ferry terminals")
              + _breadcrumb([("Home", f"{SITE}/"), ("Stations", url)]))
    return _shell(title=title, desc=desc, canonical=url,
                  h1="Auckland train stations and ferry terminals", body="\n".join(body),
                  jsonld=jsonld, footer=TT_FOOTER)


def day_trips_index() -> str:
    title = "Auckland day trips by train and ferry"
    desc = "Four Auckland day trips by public transport, with train and ferry timetables and sources for each stop."
    url = f"{SITE}/day-trips"
    items = [(g['title'], f"{url}/{slug}") for slug, g in day_trips.GUIDES.items()]
    body = ['<p>Start with one of four Auckland day trips. Check both the journey out and the journey home before you leave.</p>', '<ul>']
    for slug, g in day_trips.GUIDES.items():
        body.append(f'<li><a href="/day-trips/{_esc(slug)}">{_esc(g["title"])}</a>'
                    f' &mdash; {_esc(g["summary"])}</li>')
    body.append('</ul>')
    return _shell(title=f"{title} | Hoki", desc=desc, canonical=url, h1=title,
                  body='\n'.join(body), jsonld=_webpage_ld(title, url, desc, items, title)
                  + _breadcrumb([('Home', f'{SITE}/'), ('Day trips', url)]))


def day_trip_page(slug: str, guide: dict, day) -> str:
    title, desc = guide['title'], guide['summary']
    url = f'{SITE}/day-trips/{slug}'
    route = guide['route']
    ferry = route not in LINES
    hit = tt.ferry_by_slug(route) if ferry else None
    entry = hit[1] if hit else (_line_entry(route) if not ferry else None)
    overview = f'/ferry/{route}' if hit else (f'/line/{route}#timetables' if entry else '/timetables')
    origin, dest = guide['origin'], guide['destination']
    origin_name = 'Downtown Ferry Terminal' if ferry else _disp(origin)
    dest_name = 'Matiatia' if dest == 'Waiheke' else dest
    body = [f'<p>{_esc(desc)}</p>', '<h2>Getting there and back</h2>',
            f'<p>From <a href="{_esc(guide["origin_path"])}">{_esc(origin_name)}</a> '
            f'to <a href="{_esc(guide["destination_path"])}">{_esc(dest_name)}</a>. '
            f'Use the <a href="{day_trips.PLANNER}">Auckland Transport journey planner</a> '
            'for your exact departure, disruptions and local connections to each stop.</p>',
            f'<form method="get" action="/day-trips/{_esc(slug)}">'
            f'<label for="trip-date">Travel date (Auckland)</label> '
            f'<input id="trip-date" name="date" type="date" value="{day.isoformat()}" required> '
            '<button type="submit">Check date</button></form>']
    gi, reason = (day_trips.schedule_group(tt.data(), entry, day) if entry else
                  (None, 'Timetables are not available for this route in this build.'))
    if gi is None:
        body.append(f'<p class="warn">{_esc(reason)}</p>')
    for label, start, end in [('Outbound', origin, dest), ('Return', dest, origin)]:
        body.append(f'<h3>{label}</h3>')
        found = False
        if entry is not None and gi is not None:
            for direction in entry['dirs']:
                patterns = day_trips.ride_patterns(direction, gi, start, end)
                if not patterns:
                    continue
                if not ferry:
                    patterns = {(): set().union(*patterns.values())}
                found = True
                group = entry['groups'][gi]
                href = ferry_url(entry, direction, group) if ferry else line_tt_url(route, direction, group)
                for via, times in sorted(patterns.items()):
                    lo, hi = min(times), max(times)
                    minutes = f'{lo}–{hi}' if lo != hi else str(lo)
                    pattern = (' via ' + ', '.join(via) if via else ' without intermediate stops') if ferry else ''
                    body.append(f'<p>{minutes} min scheduled ride{_esc(pattern)}. '
                                f'<a href="{_esc(href)}">{label} timetable: '
                                f'{_esc(_disp(direction["from"]))} to {_esc(_disp(direction["to"]))}</a>.</p>')
        if not found:
            if gi is not None:
                body.append('<p>No direct ride is shown in this timetable for this direction and date.</p>')
            body.append(f'<p><a href="{_esc(overview)}">Route timetables</a> or '
                        f'<a href="{day_trips.PLANNER}">plan the {label.lower()} trip with Auckland Transport</a>.</p>')
    if gi is not None:
        body.append('<p class="sub">Scheduled ride times, not live predictions. Check your exact trip before setting out.</p>')
    body.append('<h2>Places to visit</h2><ol>')
    for stop in guide['stops']:
        source = stop['source_url']
        body.append(f'<li><h3>{_esc(stop["place"])}</h3><p>{_esc(stop["description"])} '
                    f'<a href="{_esc(source)}">Source: {_esc(urlsplit(source).hostname)}</a>.</p></li>')
    body.append(f'</ol><p class="sub">Sources checked <time datetime="{day_trips.CHECKED}">'
                '16 December 2026</time>. <a href="https://github.com/itwasfinewhenilasttouchedit/akl-train-map/issues">'
                'Suggest a correction</a>.</p><p><a href="/day-trips">All day trips</a></p>')
    return _shell(title=f'{title} | Hoki', desc=desc, canonical=url, h1=title, body='\n'.join(body),
                  jsonld=_breadcrumb([('Home', f'{SITE}/'), ('Day trips', f'{SITE}/day-trips'), (title, url)]),
                  footer=TT_FOOTER + ' Auckland Transport data: <a href="https://creativecommons.org/licenses/by/4.0/">'
                  'CC BY 4.0</a>. Hoki is not affiliated with Auckland Transport.')


# ------------------------------------------------------------------ delays
# /delays: the whole rail network's state on one crawlable page. Every number
# comes from AT's realtime feed as the server already holds it (no new poll):
# trains running late now, rail trips AT has cancelled today, AT's own rail
# alerts, and an on-time share from the archive. Nothing is shown as current
# when the feed is stale; the page says the data could not be checked.
DELAY_LIST_S = 120     # +-1 min is clock truncation, not a delay (_delay_text)
DELAY_LATE_S = 300     # the on-time line: under 5 min late


def _route_line(route: str) -> tuple[str | None, str]:
    """AT route id ("E-W-201" or "E-W") -> (line slug, display name)."""
    code = str(route or "")
    for r, slug in LINE_OF_ROUTE.items():
        if code == r or code.startswith(r + "-"):
            return slug, LINES[slug]["name"]
    return None, code or "Train"


def _line_link(route: str) -> str:
    slug, name = _route_line(route)
    return f'<a href="/line/{_esc(slug)}">{_esc(name)}</a>' if slug else _esc(name)


def _mins(sec: int) -> str:
    m = int(sec // 60)   # floor, so "5 min" always means the 5-min line was crossed
    return f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d} min"


def delays_page(data: dict | None, alerts: dict | None, punct: dict | None,
                fresh: bool, now=None) -> str:
    """Server-rendered network delay board. `fresh` is the caller's verdict
    that `data` is a current, non-stale snapshot (same test as the station
    pages' cancellation check)."""
    when = _asof_when(now)
    url = f"{SITE}/delays"
    title = "Auckland train delays now: late and cancelled trains | Hoki"
    desc = ("Auckland trains running late right now, rail trips cancelled today, Auckland "
            "Transport alerts and today's on-time share, from AT's live feed.")
    body = ['  <div class="card">',
            f'    <p class="sub">Page generated at {_esc(when.strftime("%-I:%M %p").lower())} '
            f'{_esc(when.strftime("%a %-d %b"))}, Auckland time. Refreshes when you reload.</p>']
    trains = ((data or {}).get("trains") or []) if fresh else []
    running: dict[str, dict] = {}
    for t in trains:
        if t.get("in_service") and t.get("trip_id") and t.get("delay_s") is not None:
            running.setdefault(str(t["trip_id"]), t)     # a 6-car reports twice
    late = sorted((t for t in running.values() if t["delay_s"] >= DELAY_LIST_S),
                  key=lambda t: -t["delay_s"])
    today = when.strftime("%Y%m%d")
    canc = []
    for tid, c in (((data or {}).get("cancellations") or {}).items() if fresh else []):
        rid = str(c.get("route_id") or "")
        if not any(rid == r or rid.startswith(r + "-") for r in LINE_OF_ROUTE):
            continue
        if str(c.get("start_date") or "") != today:
            continue
        if c.get("cancelled") or c.get("skipped"):
            canc.append((tid, c))
    canc.sort(key=lambda x: str(x[1].get("start_time") or ""))
    if not fresh:
        body.append('    <p class="warn">Live train data could not be checked just now, so this '
                    'page cannot say which trains are late or cancelled. Try again in a minute, or '
                    'open the <a href="/">live map</a>.</p>')
    else:
        n5 = sum(1 for t in running.values() if t["delay_s"] >= DELAY_LATE_S)
        full = sum(1 for _t, c in canc if c.get("cancelled"))
        if running:
            body.append(f'    <p><strong>{len(running)}</strong> trains in service with a live time. '
                        f'<strong>{len(late)}</strong> running 2 minutes or more late, '
                        f'<strong>{n5}</strong> of them 5 minutes or more.</p>')
        else:
            body.append('    <p>There are no in-service trains with a live time to check for delays.</p>')
        body.append(f'    <p><strong>{full}</strong> rail trip{"" if full == 1 else "s"} cancelled today in AT&rsquo;s live feed.</p>')
    body.append('    <a class="mapcta" href="/">Open the live map</a>')
    body.append('  </div>')

    body.append('  <h2 id="late">Running late now</h2>')
    if fresh and late:
        body.append('  <table class="sum"><thead><tr><th scope="col">Line</th><th scope="col">To</th>'
                    '<th scope="col">Between</th><th scope="col">Late by</th></tr></thead><tbody>')
        for t in late:
            between = " &rarr; ".join(_esc(_disp(x)) for x in (t.get("from"), t.get("to")) if x)
            body.append(f'    <tr><td>{_line_link(t.get("route"))}</td><td>{_esc(_disp(t.get("dest") or ""))}</td>'
                        f'<td>{between or "&ndash;"}</td><td>{_esc(_mins(t["delay_s"]))}</td></tr>')
        body.append('  </tbody></table>')
    elif fresh and running:
        body.append('  <p class="ok">None of the trains with a live time is marked 2 minutes or more late.</p>')
    elif fresh:
        body.append('  <p class="sub">Not available: no in-service trains have a live time.</p>')
    else:
        body.append('  <p class="sub">Not available: live data could not be checked.</p>')

    body.append('  <h2 id="cancelled">Cancelled today</h2>')
    if fresh and canc:
        trips = (live.GEO.get("trips") or {})
        body.append('  <table class="sum"><thead><tr><th scope="col">Scheduled start</th><th scope="col">Line</th>'
                    '<th scope="col">Trip</th><th scope="col">Status</th></tr></thead><tbody>')
        for tid, c in canc:
            tr = trips.get(tid) or {}
            calls = tr.get("calls") or []
            names = [live.station(calls[0][0]), live.station(calls[-1][0])] if calls else []
            trip = " &rarr; ".join(_esc(_disp(n)) for n in names if n) or "&ndash;"
            status = ("Cancelled" if c.get("cancelled") else
                      "Skips " + ", ".join(_esc(_disp(live.station(x) or x)) for x in c.get("skipped") or []))
            st = str(c.get("start_time") or "")[:5]
            body.append(f'    <tr><td>{_esc(st) or "&ndash;"}</td><td>{_line_link(c.get("route_id"))}</td>'
                        f'<td>{trip}</td><td>{status}</td></tr>')
        body.append('  </tbody></table>')
    elif fresh:
        body.append('  <p class="ok">No rail trips are marked cancelled for today in AT&rsquo;s live feed.</p>')
    else:
        body.append('  <p class="sub">Not available: live data could not be checked.</p>')

    body.append('  <p class="sub">Only trips with a service date of today in the feed are included; '
                'trips without a service date are excluded. Start times are scheduled.</p>')
    body.extend(line.replace(' Rider reports are separate and listed below.', '')
                for line in _alerts_html(alerts, "", list(LINE_OF_ROUTE), scope="Auckland trains", n_up=5))

    body.append('  <h2 id="on-time">On time today</h2>')
    if punct and punct.get("trips"):
        pct = round(100 * punct["on_time"] / punct["trips"])
        body.append(f'  <p><strong>{pct}%</strong> of {punct["trips"]} train trips so far today were '
                    'under 5 minutes late at their latest live reading.</p>')
        body.append('  <ul>')
        for route, v in sorted(punct.get("routes", {}).items(), key=lambda kv: _route_line(kv[0])[1]):
            if v["trips"]:
                body.append(f'    <li>{_line_link(route)}: {round(100 * v["on_time"] / v["trips"])}% '
                            f'of {v["trips"]} trips</li>')
        body.append('  </ul>')
        body.append('  <p class="sub">Hoki&rsquo;s own measure from the vehicle feed, not Auckland '
                    'Transport&rsquo;s official punctuality figure. Each trip counts by its latest recorded '
                    'in-service delay reading today, which may precede the end of its run or be out of date. '
                    'Trips the feed gave no delay for are left out.</p>')
    else:
        body.append('  <p class="sub">Not available yet today.</p>')

    body.append('  <h2>Lines</h2>')
    body.append('  <ul class="cols">')
    for s_, meta in LINES.items():
        body.append(f'    <li><a class="chip" href="/line/{_esc(s_)}">{_esc(meta["name"])}</a></li>')
    body.append('  </ul>')
    # Breadcrumb only: _webpage_ld stamps the timetable build date as
    # dateModified, which would be false on a page that changes every poll.
    jsonld = _breadcrumb([("Home", f"{SITE}/"), ("Delays", url)])
    footer = ("Live data from Auckland Transport&rsquo;s open realtime feeds, used under "
              '<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>. '
              "Hoki is not affiliated with Auckland Transport.")
    return _shell(title=title, desc=desc, canonical=url, h1="Auckland train delays now",
                  body="\n".join(body), jsonld=jsonld, footer=footer)



def privacy_page() -> str:
    """What Hoki collects. Every claim here is checked against the code:
    accesslog.py, feedback.py, auth.py, agent_access.py, agent_api.py and
    the map's localStorage keys. Change this page when any of those change."""
    body = """
  <p class="sub">Last updated 15 December 2026.</p>
  <p>Hoki is an independent site showing Auckland trains and ferries. It is not
  affiliated with Auckland Transport. It has no ads, uses no third-party analytics
  and sells nothing about anyone.</p>

  <h2>Looking at the map and pages</h2>
  <ul>
    <li>You do not need an account. Hoki sets no cookies when you view pages.</li>
    <li>Display settings and favourite stations are kept in your browser&rsquo;s
    local storage on your device.</li>
    <li>Our server keeps an access log: time, IP address, page requested, response
    status and size, referring page and browser name. We use it only for our own
    traffic statistics, shown on a private dashboard, and to deal with abuse. Log
    files are rotated by size, so the oldest entries are deleted as new traffic
    arrives. The statistics built from them, which can include IP addresses, have no
    fixed expiry.</li>
    <li>Traffic passes through Cloudflare, which protects and delivers the site and
    processes IP addresses under
    <a href="https://www.cloudflare.com/privacypolicy/">its own privacy policy</a>.</li>
    <li>The map background is loaded by your browser from Esri (ArcGIS), which
    receives your IP address when it serves those map tiles.</li>
  </ul>

  <h2>Reports and votes</h2>
  <ul>
    <li>Train reports are anonymous. We keep what you enter (train, category,
    severity, note, carriage, time) and no name or contact details.</li>
    <li>To stop double votes your browser makes a random token. We store only a salted
    hash of it.</li>
  </ul>

  <h2>Fleet accounts</h2>
  <p>If you sign in to track fleet progress we keep your email address and username.
  Signing in sets one session cookie, which lasts up to 30 days.</p>

  <h2>AI assistants and apps</h2>
  <ul>
    <li>The no-key text boards (<code>/station/&hellip;/next.txt</code>) and the public
    MCP endpoint need no account. Their requests appear in the access log like any
    page. The IP address there is usually the AI provider&rsquo;s server, not
    yours. We do not log what an assistant asks the MCP endpoint, and the IP is held
    only as a salted hash for up to an hour, for rate limiting.</li>
    <li>For an agent API key we keep the operator&rsquo;s email address and the
    agent&rsquo;s name, and delete them 30 days after the last key is revoked. Keys
    are stored only as hashes. Usage is counted per key per day, without IP addresses,
    and those counts are deleted after 90 days.</li>
    <li>Anything you type into an AI assistant is handled by that assistant&rsquo;s
    provider under its own policy. Hoki receives only the requests the assistant
    sends to us.</li>
  </ul>

  <h2>Data we show</h2>
  <p>Train and ferry data is Auckland Transport&rsquo;s open data, used under
  <a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>.</p>

  <h2>Questions</h2>
  <p>Open an issue on
  <a href="https://github.com/itwasfinewhenilasttouchedit/akl-train-map/issues">GitHub</a>.
  Issues there are public, so leave out anything personal.</p>
"""
    return _shell(title="Privacy | Hoki", desc="What Hoki collects when you use the map, "
                  "reports, Fleet accounts and AI assistants, and how long it is kept.",
                  canonical=f"{SITE}/privacy", h1="Privacy", body=body)


def timetable_urls() -> list[str]:
    """Every timetable page path, for the sitemap and the tests."""
    urls = ["/timetables"]
    for slug in LINES:
        e = _line_entry(slug)
        for d in (e or {}).get("dirs", []):
            for g in e["groups"]:
                urls.append(line_tt_url(slug, d, g))
    urls += [ferry_url(e) for _c, e in tt.ferry_routes()]
    return urls


def _json(s: str) -> str:
    """JSON string literal, safe to embed inside a <script> block."""
    import json as _j
    return _j.dumps(s).replace("</", "<\\/")


SITEMAP_LASTMOD = "2026-12-10"   # station/terminal/line page content revised


def sitemap() -> str:
    """Every crawlable URL with a stable page-data revision date.

    Timetable pages carry the date their schedule was baked (tt "built"), so
    a redeploy with a new GTFS moves exactly those lastmods.
    """
    urls = [f"{SITE}/"]
    urls += [f"{SITE}/line/{s}" for s in LINES]
    urls += [f"{SITE}/station/{station_slug(s['name'])}" for s in stations()]
    urls += [f"{SITE}/terminal/{terminal_slug(t['name'])}" for t in ferry_terminals()]
    urls.append(f"{SITE}/stations")
    urls.append(f"{SITE}/delays")
    urls.append(f"{SITE}/privacy")
    built = tt.data().get("built") if tt.data() else None
    tt_urls = [f"{SITE}{u}" for u in timetable_urls()] if built else []
    rows = [f"<url><loc>{u}</loc><lastmod>{SITEMAP_LASTMOD}</lastmod><changefreq>"
            f"{'daily' if u.endswith('/') else 'weekly'}</changefreq></url>"
            for u in urls]
    rows += [f"<url><loc>{_esc(u)}</loc><lastmod>{_esc(built)}</lastmod>"
             "<changefreq>weekly</changefreq></url>" for u in tt_urls]
    rows += [f'<url><loc>{SITE}{p}</loc><lastmod>{day_trips.CHECKED}</lastmod></url>'
             for p in ['/day-trips'] + [f'/day-trips/{slug}' for slug in day_trips.GUIDES]]
    rows = "\n".join(rows)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{rows}\n</urlset>\n")
