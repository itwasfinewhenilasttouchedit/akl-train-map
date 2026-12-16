"""Auckland live train map — web server.

No API signup needed: see src/live.py for how positions are derived from
Auckland Transport's open departures endpoint plus the open GTFS feed.

Run:  .venv/bin/python src/server.py      ->  http://localhost:8731
"""
from __future__ import annotations

import os
import sys
import json
import math
import time
import hashlib
import secrets
import asyncio
import logging
import ipaddress
from pathlib import Path
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).resolve().parent))
import archive   # noqa: E402
import accesslog # noqa: E402
import live      # noqa: E402
import feed_client  # noqa: E402
import alerts    # noqa: E402
import board
import consist   # noqa: E402
import consist_at   # noqa: E402
import order_latch  # noqa: E402
import journey   # noqa: E402
import feedback  # noqa: E402
import events    # noqa: E402
import pages     # noqa: E402
import service   # noqa: E402
import auth      # noqa: E402
import agent_api  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
LOG = logging.getLogger("akl.server")

WEB = Path(__file__).resolve().parent.parent / "web"

# The app shell (index.html, admin.html) must NEVER be heuristically cached.
#
# FileResponse sends `etag` and `last-modified` but no `Cache-Control`. With no
# explicit directive a browser is free to invent a freshness lifetime from
# last-modified (RFC 9111 "heuristic expiration"), and mobile browsers are
# aggressive about it — iOS Safari in particular will keep serving a stale
# shell for hours and never send the conditional request that the etag exists
# to answer. This is how a shipped, verified fix stays invisible on a phone
# while being provably correct on the server.
#
# `no-cache` (not `no-store`) is the right directive: the response may still be
# stored, but it must be revalidated every time. The etag then makes that a
# cheap 304 rather than a re-download of ~115 KB.
#
# Only the shell is covered. /static/* keeps normal caching because those are
# genuinely static, and the API responses set their own policy.
_SHELL_CACHE = {
    "Cache-Control": "no-cache, must-revalidate",
    "Pragma": "no-cache",
}

POLL_SECONDS = 20
# off = serve the TRAINS_CACHE snapshot only and never poll AT (CI render suites need a fixed fleet)
LIVE_FEED = os.environ.get("LIVE_FEED", "on").strip().lower() != "off"

# Service alerts are human-authored notices; they change on the order of hours.
# Matched to alerts.CACHE_TTL_S so the archive poller and any browser request
# share one upstream fetch instead of each paying for their own.
ALERT_POLL_SECONDS = int(os.environ.get("ALERT_POLL_SECONDS", "300"))

STATE: dict = {"data": None, "error": None, "fetched": 0}

# Last good payload, staged on the volume next to the feedback DB (not in the
# image: it is state, and the image is read-only in spirit). One server-side
# poller already fans out to every browser, so this is purely about surviving a
# RESTART: without it a redeploy serves an empty map until the first poll lands,
# which is how "0 in service" reached a visitor. Positions a few minutes old,
# honestly labelled with their age, beat no map at all.
CACHE = Path(os.environ.get("TRAINS_CACHE")
             or (Path(os.environ["FEEDBACK_DB"]).parent / "last_trains.json"
                 if os.environ.get("FEEDBACK_DB")
                 else Path(__file__).resolve().parent.parent / "output" / "last_trains.json"))

# Don't serve a cache older than this on boot. Train positions go from "useful"
# to "actively misleading" fairly fast, and a machine that has been down
# overnight should show the warming state rather than yesterday's rush hour.
CACHE_MAX_AGE_S = 900
HOLD_EMPTY_MAX_S = 1800   # keep last good map this long when the feed returns nothing

# Latched 6-car front/rear orders. Persisted beside the cache (and so on the
# volume in production): the order is derived only while a train MOVES, so
# losing the store on a redeploy would blank the order for every stationary
# 6-car until it next pulls away. State, not image content.
LATCH_PATH = Path(os.environ.get("ORDER_LATCH")
                  or (Path(os.environ["FEEDBACK_DB"]).parent / "order_latch.json"
                      if os.environ.get("FEEDBACK_DB")
                      else Path(__file__).resolve().parent.parent / "output" / "order_latch.json"))

_LATCH: order_latch.OrderLatch | None = None


def _latch() -> "order_latch.OrderLatch":
    global _LATCH
    if _LATCH is None:
        _LATCH = order_latch.OrderLatch(LATCH_PATH)
    return _LATCH


def _save_cache(d: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(CACHE)          # atomic: never a half-written cache
    except Exception as e:
        LOG.warning("could not stage cache: %s", e)


def _load_cache() -> None:
    """Seed STATE from the staged payload so a restart has data immediately."""
    try:
        if not CACHE.exists():
            return
        d = json.loads(CACHE.read_text())
        age = int(time.time()) - int(d.get("ts", 0))
        if age > CACHE_MAX_AGE_S:
            LOG.info("staged cache is %ds old, ignoring", age)
            return
        STATE["data"] = d
        STATE["fetched"] = int(d.get("ts", 0))
        LOG.info("warm start: %d trains from staged cache, %ds old",
                 d.get("count", 0), age)
    except Exception as e:
        LOG.warning("could not load staged cache: %s", e)


async def alert_poller() -> None:
    """Fetch and archive service alerts on their own clock.

    `/api/alerts` cannot be the recording hook: it only runs when a browser
    asks, so an unvisited night would archive nothing and the disruption that
    explains the morning's delays would be missing. This loop runs regardless
    of traffic.

    It costs no extra AT calls in practice — `alerts.fetch()` has a 300 s cache
    and this ticks at the same interval, so browser requests continue to be
    served from that cache rather than adding upstream load.
    """
    while True:
        try:
            key = live.api_key()
            if key or feed_client.enabled():
                payload = await alerts.fetch(
                    key or "",
                    rail_routes=live.RAIL_ROUTE_IDS,
                    rail_stop_ids=set(live.STOP_IDS),
                    stop_code=live.STOP_IDS,
                    station_name=live.station,
                )
                a = archive.get()
                if a is not None:
                    new = await asyncio.get_running_loop().run_in_executor(
                        None, a.record_alerts, payload)
                    if new:
                        LOG.info("alerts: %d new revision(s) archived "
                                 "(%d now, %d upcoming)", new,
                                 len(payload.get("now") or []),
                                 len(payload.get("upcoming") or []))
        except Exception as e:                                  # noqa: BLE001
            # Never let the alert archive take the app down; the live map is
            # the product and alerts are a side channel.
            LOG.warning("alert poll failed: %s", e)
        await asyncio.sleep(ALERT_POLL_SECONDS)


async def eventfinda_poller() -> None:
    """Pull Eventfinda daily into the private archive; never affect the map."""
    password = os.environ.get("EVENTFINDA_API")
    if not password:
        return
    while True:
        try:
            rows = await events.fetch_eventfinda("wwwhokiconz", password)
            a = archive.get()
            if a is not None:
                await asyncio.get_running_loop().run_in_executor(
                    None, a.record_eventfinda, rows)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Eventfinda poll failed: %s", exc)
            a = archive.get()
            if a is not None:
                await asyncio.get_running_loop().run_in_executor(
                    None, a.record_eventfinda_failure,
                    f"{type(exc).__name__}: {exc}")
        await asyncio.sleep(86400)


async def poller() -> None:
    if not LIVE_FEED:
        LOG.info("LIVE_FEED=off: serving cached snapshot, not polling AT")
        return
    while True:
        try:
            fresh = await live.collect()
            prev = STATE["data"]
            # AT's feed sometimes answers 200 with no vehicles during an
            # outage. That is a failed read, not "no trains running": keep the
            # last good payload (its age_s tells the client how old it is)
            # rather than blanking the map. Only hold it for HOLD_EMPTY_MAX_S;
            # beyond that an empty map is the honest picture.
            if (not fresh.get("trains") and prev and prev.get("trains")
                    and int(time.time()) - int(prev.get("ts", 0)) < HOLD_EMPTY_MAX_S):
                raise RuntimeError("feed returned no vehicles; showing last good positions")
            STATE["data"] = fresh
            STATE["fetched"] = int(time.time())
            STATE["error"] = None
            await asyncio.get_running_loop().run_in_executor(None, _annotate_consists)
            _record_position_history(STATE["data"])
            _save_cache(STATE["data"])
            # Archive AFTER annotation so consist/order/source land in history,
            # and in the executor because SQLite writes are blocking. Failures
            # are swallowed inside record(): the live map is the product.
            a = archive.get()
            if a is not None:
                await asyncio.get_running_loop().run_in_executor(
                    None, a.record, STATE["data"])
            LOG.info("poll ok: %d trains in %dms",
                     STATE["data"]["count"], STATE["data"]["poll_ms"])
        except Exception as e:
            STATE["error"] = f"{type(e).__name__}: {e}"
            LOG.warning("poll failed: %s", STATE["error"])
            # Record the gap explicitly: a hole in `obs` must not be
            # indistinguishable from "no trains were running".
            a = archive.get()
            if a is not None:
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None, a.record_failure, STATE["error"])
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.sleep(POLL_SECONDS)


def _annotate_consists() -> None:
    """Attach consist info to the train payload, and rescue trailing halves.

    THE LOGIC NOW LIVES IN `service.annotate()`.

    This function used to be 125 lines of rules operating on loose vehicle
    dicts, and that was the defect: `in_service` meant three different things
    ("has a trip", "is carrying passengers", "should be drawn"), nothing owned
    "the train running trip X", and the draw predicate had to be kept
    byte-identical here and in the client's JavaScript by hand.

    `src/service.py` owns those rules now, with the entity that was missing.
    The behaviour is unchanged and that is enforced, not asserted:
    `src/test_service_parity.py` extracts THIS function's previous
    implementation from git (`842a8c4^`) and diffs both versions key-by-key
    across six captured production payloads, plus the two awkward cases (the
    trip on the REAR set; a coupled pair with no trip on either half, which
    must still draw two icons). Six deliberate sabotages were each caught by a
    relevant assertion.

    Kept as a named function rather than inlined at the call site so the
    poller's error handling, the log line, and the archive's expectations all
    stay exactly where they were.
    """
    d = STATE.get("data")
    if not d:
        return
    couples = _consist_map() if (d.get("trains") or []) else {}
    counters = service.annotate(d, couples, feedback.set_number)
    if couples:
        LOG.info("consist: %s; rescued %d trailing half/halves "
                 "(%d re-ordered by geometry)",
                 consist_at.summarise(couples), counters["rescued"],
                 counters["regeom"])


# The service-count arithmetic moved into service.recount(). `test_count.py`
# pins it through this name, and that gate is worth keeping pointed at the
# live implementation rather than rewritten to match a new one.
_recount_services = service.recount


app = FastAPI(title="Auckland live train map")


@app.middleware("http")
async def _strip_trailing_slash(request: Request, call_next):
    """/station/waitemata/ -> 301 /station/waitemata, in one hop.

    Starlette's own redirect_slashes answered 307 with an absolute
    http:// Location (it builds the URL from the proxied scheme), so a
    crawler went 307 -> http -> 301 -> https. A relative Location keeps
    the scheme and host the browser used; 301 says the slash-less URL is
    the canonical one. Page GET/HEAD only: /api and /static are untouched.
    """
    path = request.url.path
    if (request.method in ("GET", "HEAD") and len(path) > 1 and path.endswith("/")
            and not path.startswith(("/api/", "/static/"))):
        target = path.rstrip("/") or "/"
        target = pages.HUB_REDIRECTS.get(target, target)   # /line/ -> hub in one hop
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, status_code=301)
    return await call_next(request)


@app.on_event("startup")
async def _startup() -> None:
    feedback.init_db()
    auth.init_db()
    archive.init()
    _load_cache()
    asyncio.create_task(poller())
    asyncio.create_task(alert_poller())
    if os.environ.get("EVENTFINDA_API"):
        asyncio.create_task(eventfinda_poller())


@app.get("/api/trains")
async def api_trains() -> JSONResponse:
    d = STATE["data"]
    if d is None:
        # First poll has not finished yet (takes ~3-8s from a cold start).
        # `warming` is an explicit flag rather than something the client has to
        # infer from a zero count: a genuine "no trains anywhere" reading and
        # "I have not looked yet" are completely different claims, and the
        # client must not present the second as the first. age_s is deliberately
        # absent — there is no data, so it has no age.
        return JSONResponse({"count": 0, "in_service": 0, "out_of_service": 0,
                             "trains": [], "warming": True,
                             "error": STATE["error"]})
    out = dict(d)
    out["age_s"] = int(time.time()) - d["ts"]
    out["warming"] = False
    out["error"] = STATE["error"]
    return JSONResponse(out)


def _revision() -> str | None:
    """The git commit this process is running, or None.

    WHY THIS EXISTS
    ---------------
    Phase 2 was a parity refactor: production looked healthy afterwards, but
    the live invariants (`in_service == drawn icons`, no contradictions) held
    BEFORE the change too, so "healthy" proved nothing about WHICH revision
    was running. `server.py` is not served, so there was no hash to compare,
    and the deploy host's SSH host key is not covered by our certificate
    authority, so it cannot simply be asked. A deploy was therefore
    unverifiable from outside. That is a bad property for a box that redeploys
    itself unattended every five minutes.

    Read from `.git` directly rather than shelling out to `git`: no subprocess
    on the request path, no dependency on a git binary in the runtime image,
    and it still works when the deploy is a plain `git pull`. `APP_REVISION`
    overrides it for image-based deploys that ship no `.git`.

    Resolved once at import. A redeploy restarts the process, so a cached
    value cannot go stale without the cache going with it.
    """
    env = os.environ.get("APP_REVISION")
    if env:
        return env.strip()[:40] or None
    try:
        git = Path(__file__).resolve().parent.parent / ".git"
        if git.is_file():
            line = git.read_text().strip()
            if line.startswith("gitdir:"):
                git = Path(line.split(":", 1)[1].strip())
                if not git.is_absolute():
                    git = (git.parent / git).resolve()
        common = git
        commondir = git / "commondir"
        if commondir.exists():
            raw = commondir.read_text().strip()
            common = (git / raw).resolve() if not Path(raw).is_absolute() else Path(raw)
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head[:40]  # detached HEAD is already a sha
        ref = head.split(None, 1)[1].strip()
        direct = common / ref
        if direct.exists():
            return direct.read_text().strip()[:40]
        # Packed refs: a freshly cloned or gc'd repo has no loose ref file.
        for line in (git / "packed-refs").read_text().splitlines():
            if line.startswith("#") or " " not in line:
                continue
            sha, name = line.split(None, 1)
            if name.strip() == ref:
                return sha[:40]
    except Exception:
        # Never let a missing or odd .git stop the app serving trains.
        return None
    return None


REVISION = _revision()
GEO_FALLBACK = None
try:
    _fallback_path = Path(__file__).resolve().parent.parent / "output" / "geo_fallback.json"
    if _fallback_path.exists():
        GEO_FALLBACK = json.loads(_fallback_path.read_text())
except (OSError, json.JSONDecodeError):
    GEO_FALLBACK = None


@app.get("/api/health")
async def api_health() -> dict:
    d = STATE["data"]
    return {"ok": d is not None and STATE["error"] is None,
            "trains": d["count"] if d else 0,
            "source": d.get("source") if d else None,
            # only the keyless fallback polls stations; the realtime feed is one request
            "stops_polled": d.get("stops_polled") if d else 0,
            "vehicles_in_feed": d.get("vehicles_in_feed") if d else None,
            "with_prediction": d.get("with_prediction") if d else None,
            "poll_ms": d["poll_ms"] if d else None,
            "feedback": feedback.stats(repeat=False)["reports"],
            "last_fetch": STATE["fetched"], "error": STATE["error"],
            # Lets a deploy be verified from outside, which it previously
            # could not be -- see _revision().
            "revision": REVISION,
            "geo_fallback": GEO_FALLBACK}


@app.get("/api/archive")
async def api_archive(unit: str | None = None, limit: int = 200) -> JSONResponse:
    """Archive stats, or one unit's recorded history.

    Read-only and deliberately dull: the archive is for later analysis, not a
    live feature. `?unit=AMP 281` returns that unit's observations newest
    first — the query the (unit_pk, ts) primary key is shaped for.
    """
    a = archive.get()
    if a is None:
        return JSONResponse({"enabled": False})
    if unit:
        return JSONResponse({"enabled": True, "unit": unit,
                             "rows": a.history(unit, min(int(limit), 2000))})
    return JSONResponse(a.stats())


_FLEET_TTL_S = 300
# (expires_at, rows). Raw `fleet()` rows are cached, NOT the folded result:
# folding 186 rows is microseconds, and the fold is MUTATED by the live merge
# below, so handing out a shared folded dict would let one request's live
# annotation leak into the next one's cached copy.
_fleet_cache: tuple[float, list[dict]] = (0.0, [])


async def _fleet_archive(a) -> list[dict]:
    """`Archive.fleet()`, off the event loop and TTL-cached. See api_fleet."""
    global _fleet_cache
    if a is None:
        return []
    now = time.time()
    exp, rows = _fleet_cache
    if now < exp:
        return rows
    rows = await asyncio.get_running_loop().run_in_executor(None, a.fleet)
    _fleet_cache = (now + _FLEET_TTL_S, rows)
    return rows


@app.get("/api/fleet")
async def api_fleet() -> JSONResponse:
    """Every unit the archive has ever seen, annotated where it is running now.

    THE TWO SOURCES ARE DELIBERATELY DIFFERENT CLAIMS, AND SAY SO
    -------------------------------------------------------------
    `archive_units` is "this unit has existed in our data". `live` is "this
    unit is moving right now". A unit can have either, both, or -- on a cold
    start or with ARCHIVE_DB=off -- only the live half. `source` on each entry
    records which, so the client never has to infer absence from a zero and
    cannot present "we have not looked" as "it never ran".

    IDENTITY IS THE SET NUMBER, folded by `feedback.set_number` -- the one
    implementation. The archive's `unit` table holds BOTH real labels
    ("AMP 958") and the bare-number partner twins ("402") that `record()`
    interns for `obs.partner_pk` and that never own a row; both fold onto the
    same set, and every label seen is reported in `labels` rather than one
    being picked as canonical and the rest dropped.

    LIVE STATUS COMES FROM `service.py` VIA `d["services"]`, not from a second
    reading of the couple map: cars/ordered/in_service here are the SAME values
    the map drew, because they are literally the published ones. Reimplementing
    the consist or draw rule for this endpoint is the exact mistake a 3-phase
    refactor removed from this codebase.

    NO FLEET METADATA IS INVENTED. Build dates, depots, withdrawal status and
    liveries are not in this data, so they are not in this response. A unit
    that stopped appearing is reported as `last_ts` and nothing more -- the
    archive cannot tell "withdrawn" from "stabled all week" or from "our
    recording was off", and guessing would put a wrong fact on a screen.
    """
    a = archive.get()
    # MEASURED, not assumed: on production (78.1 MB, 1,247,568 obs rows, 186
    # unit labels) this GROUP BY takes ~455 ms. The query plan is already
    # optimal -- `SEARCH o USING PRIMARY KEY (unit_pk=?)` off the clustered
    # (unit_pk, ts) WITHOUT ROWID key, no table scan -- so there is nothing to
    # tune; it is simply half a second of CPU.
    #
    # Two consequences, both handled here rather than left to bite:
    #   1. Half a second inside `async def` blocks the WHOLE event loop, so one
    #      person opening Fleet would stall every live-map poller and request.
    #      Offloaded to a thread, exactly as `/api/archive/day` already does.
    #   2. The answer barely changes -- a new unit label appears maybe once in
    #      months -- so re-running it per request is waste. Cached for
    #      FLEET_TTL_S.
    # Only the ARCHIVE half is cached. Live annotation below is re-applied from
    # STATE on every request, so Fleet is never staler than the map itself.
    arch = await _fleet_archive(a)
    meta = {}
    if a is not None:
        rows = await asyncio.get_running_loop().run_in_executor(
            None, a.all_unit_meta)
        meta = {int(k): v for k, v in rows.items()}

    # set_no -> entry. Folded by the single set-number implementation.
    by_set: dict[int, dict] = {}
    unkeyed: list[dict] = []
    for row in arch:
        sn = feedback.set_number(row["label"])
        if sn is None:
            # No number means no identity to merge on. Reported, not dropped.
            unkeyed.append({"set_no": None, "unit": row["label"],
                            "labels": [row["label"]], "obs": row["obs"],
                            "first_ts": row["first_ts"],
                            "last_ts": row["last_ts"],
                            "source": "archive", "live": None,
                            "name": None, "note": None})
            continue
        e = by_set.get(sn)
        if e is None:
            e = by_set[sn] = {"set_no": sn, "unit": f"AM {sn}", "labels": [],
                              "obs": 0, "first_ts": None, "last_ts": None,
                              "source": "archive", "live": None}
        if sn in meta and meta[sn] is not None:
            e["name"] = meta[sn].get("name")
            e["note"] = meta[sn].get("note")
        if row["label"] not in e["labels"]:
            e["labels"].append(row["label"])
        e["obs"] += row["obs"]
        for k, pick in (("first_ts", min), ("last_ts", max)):
            if row[k] is not None:
                e[k] = row[k] if e[k] is None else pick(e[k], row[k])

    d = STATE.get("data") or {}
    trains = d.get("trains") or []
    by_id = {t.get("id"): t for t in trains}
    live_sets: set[int] = set()
    # `services[]` is built by service.publish() during the poll. Guarded
    # rather than assumed: a cold start has no payload at all, and this
    # endpoint must then report the archive honestly instead of 500ing.
    for sv in (d.get("services") or []):
        lead = by_id.get(sv.get("lead_id")) or {}
        for sn in (sv.get("set_nos") or []):
            sn = int(sn)
            live_sets.add(sn)
            e = by_set.get(sn)
            if e is None:
                # Running now, never recorded: the archive is off, or newer
                # than the unit. "live" is the honest source label.
                e = by_set[sn] = {"set_no": sn, "unit": f"AM {sn}",
                                  "labels": [], "obs": 0, "first_ts": None,
                                  "last_ts": None, "source": "live",
                                  "live": None}
            u = next((x for x in (sv.get("units") or [])
                      if feedback.set_number(x) == sn), None)
            if u and u not in e["labels"]:
                e["labels"].append(u)
            e["live"] = {
                "lead_id": sv.get("lead_id"),
                "set_nos": [int(s) for s in (sv.get("set_nos") or [])],
                "cars": sv.get("cars"),
                "ordered": bool(sv.get("ordered")),
                "in_service": bool(sv.get("in_service")),
                "route": lead.get("route") or None,
                # `line` and `speed_kmh` are merged HERE, in the live
                # annotation, and deliberately NOT into the cached archive
                # half: both are true only for this instant. A line name in a
                # 300 s cache would still name a line a stabled unit left five
                # minutes ago, and a cached speed is a number that was once
                # right -- which is worse than a dash, because a dash is
                # honest about not knowing.
                #
                # `route` is the compact code ("E-W"); `line` is the rider-
                # facing name ("Eastern / Western"). Both are carried: the
                # list shows the name, and the code is what alert matching
                # elsewhere keys on.
                "line": lead.get("line") or None,
                "from": lead.get("from") or None,
                "to": lead.get("to") or None,
                "trip_id": str(lead["trip_id"]) if lead.get("trip_id") else None,
                "speed_kmh": lead.get("speed_kmh"),
                "bearing": lead.get("bearing"),
                "lat": lead.get("lat"), "lon": lead.get("lon"),
            }
            if e["source"] == "archive":
                e["source"] = "both"

    # Open-report state, from the ONE summary implementation the map already
    # badges trains with. `n_neg`/`worst_neg` are used, NOT `n`/`worst`:
    # praise is a report too, and a unit whose only report is "lovely driver"
    # must not raise a warning triangle. That distinction already exists in
    # feedback.summary() precisely because it was once got wrong.
    try:
        fb = feedback.summary(_live_trips())
    except Exception:  # noqa: BLE001
        # A feedback-DB failure must not take the fleet list down with it. The
        # absence is reported as `reports: None` -> "not known", never as
        # "no reports", which would be an invented clean bill of health.
        fb = None
    for e in by_set.values():
        if fb is None:
            e["reports"] = None
            continue
        r = fb.get(str(e["set_no"])) or {}
        e["reports"] = {
            "n": int(r.get("n") or 0),
            "n_neg": int(r.get("n_neg") or 0),
            "worst_neg": r.get("worst_neg"),
            "n_praise": int(r.get("n_praise") or 0),
            "top_category_label": r.get("top_category_label"),
            "last": r.get("last"),
        }
    for e in unkeyed:
        # No set number means no key into the summary, so the state is unknown
        # rather than clean.
        e["reports"] = None

    units = sorted(by_set.values(), key=lambda e: e["set_no"]) + unkeyed
    for e in units:
        e["labels"].sort()
    return JSONResponse({
        "archive": a is not None,
        "warming": not trains,
        "count": len(units),
        "live_count": len(live_sets),
        "archive_count": sum(1 for e in units if e["source"] != "live"),
        "ts": d.get("ts"),
        "units": units,
    })


@app.get("/api/fleet/progress")
async def api_fleet_progress(request: Request) -> JSONResponse:
    user = _fleet_user(request)
    if not user:
        return JSONResponse({"authenticated": False, "total": 0, "ridden": 0, "set_nos": []}, status_code=401)
    fleet = json.loads(bytes((await api_fleet()).body).decode())
    available = {int(u["set_no"]) for u in fleet.get("units", []) if u.get("set_no")}
    ridden = auth.ridden_for_user(user["id"]) & available
    return JSONResponse({"authenticated": True, "username": user["username"],
                         "total": len(available), "ridden": len(ridden),
                         "set_nos": sorted(ridden)})


@app.get("/api/fleet/leaderboard")
async def api_fleet_leaderboard(request: Request, limit: int = 20) -> JSONResponse:
    """Public counts only; no email, GPS, timestamps, or verification telemetry."""
    limit = max(1, min(int(limit or 20), 100))
    user = _fleet_user(request)
    with auth._conn() as c:
        rows = c.execute("""SELECT u.username, COUNT(DISTINCT r.set_no) AS count
          FROM fleet_user u JOIN fleet_ride r ON r.user_id=u.id
          WHERE u.username IS NOT NULL
          GROUP BY u.id ORDER BY count DESC, u.username_cf ASC LIMIT ?""", (limit,)).fetchall()
        all_rows = c.execute("""SELECT u.id, u.username, u.username_cf,
          COUNT(DISTINCT r.set_no) AS count FROM fleet_user u
          LEFT JOIN fleet_ride r ON r.user_id=u.id WHERE u.username IS NOT NULL GROUP BY u.id
          ORDER BY count DESC, u.username_cf ASC""").fetchall()
    top = [{"username": r["username"], "count": int(r["count"]),
            "owner": r["username"].casefold() == auth.OWNER_USERNAME.casefold()} for r in rows]
    mine = None
    if user:
        for rank, r in enumerate(all_rows, 1):
            if r["id"] == user["id"]:
                mine = {"rank": rank, "username": r["username"], "count": int(r["count"]),
                        "owner": r["username"].casefold() == auth.OWNER_USERNAME.casefold()}
                break
    return JSONResponse({"entries": [{"rank": i + 1, **e} for i, e in enumerate(top)],
                         "me": mine})


@app.get("/api/fleet/{set_no}")
async def api_fleet_unit(set_no: int) -> JSONResponse:
    """One set: what the archive recorded, what it is doing now, who reported it.

    THE COVERAGE WINDOW IS PART OF THE ANSWER, NOT A FOOTNOTE
    ---------------------------------------------------------
    `archive.coverage` carries the archive's own first/last observation and the
    span in hours. At the time of writing that span is DAYS, not years --
    recording began 2026-11-23 -- so "12,000 observations" and "top speed
    112 km/h" are statements about a few days and must be rendered as such. A
    page that showed those numbers bare would read as a service history. The
    client prints the window beside the stats for exactly this reason.

    NOTHING HERE IS MODELLED. Every figure is a count, a min/max, or a value
    copied from a row:
      * `archive.obs` / `days` / `days_active` -- counts of stored rows.
      * `archive.top_speed` -- the single fastest row with `fix_age_s <= 60`,
        returned WITH the coupled partner's speed at the same second. An
        uncorroborated record is reported as uncorroborated rather than
        quietly presented as fact: AM-class EMUs are geared for 110 km/h, and
        a lone GPS spike is indistinguishable from a record until the other
        half of the consist agrees.
      * `live` -- the SAME published service block /api/fleet serves, so the
        two screens cannot disagree about what a unit is doing.
      * `reports` -- `feedback.list_reports`, the same rows the popup shows.

    Mileage, build date, depot, refurbishment and withdrawal status are NOT
    here because they are not in this data. See /api/fleet's docstring.
    """
    if set_no <= 0 or set_no > 9999:
        return JSONResponse({"error": "not a set number"}, status_code=400)
    a = archive.get()

    # Labels come from the archive's own `unit` table folded by the ONE
    # set-number implementation -- not from a guessed "AMP {n}", which would
    # miss the bare-number partner twins and under-count every stat below.
    labels: list[str] = []
    for row in await _fleet_archive(a):
        if feedback.set_number(row["label"]) == set_no:
            labels.append(row["label"])
    labels.sort()

    stats = {"enabled": False}
    if a is not None:
        stats = await asyncio.get_running_loop().run_in_executor(
            None, a.unit_stats, labels)

    unit_meta = None
    if a is not None:
        unit_meta = await asyncio.get_running_loop().run_in_executor(
            None, a.get_unit_meta, set_no)

    d = STATE.get("data") or {}
    by_id = {t.get("id"): t for t in (d.get("trains") or [])}
    live = None
    for sv in (d.get("services") or []):
        if set_no not in {int(s) for s in (sv.get("set_nos") or [])}:
            continue
        lead = by_id.get(sv.get("lead_id")) or {}
        partner = [int(s) for s in (sv.get("set_nos") or [])
                   if int(s) != set_no]
        live = {
            "lead_id": sv.get("lead_id"),
            "cars": sv.get("cars"),
            "ordered": bool(sv.get("ordered")),
            "in_service": bool(sv.get("in_service")),
            "set_nos": [int(s) for s in (sv.get("set_nos") or [])],
            "partner_set": partner[0] if partner else None,
            "line": lead.get("line") or None,
            "route": lead.get("route") or None,
            "speed_kmh": lead.get("speed_kmh"),
            "from": lead.get("from") or None,
            "to": lead.get("to") or None,
            "dest": lead.get("dest") or None,
            "delay_s": lead.get("delay_s"),
            "platform": lead.get("platform") or None,
            "trip_id": str(lead["trip_id"]) if lead.get("trip_id") else None,
            "lat": lead.get("lat"), "lon": lead.get("lon"),
        }
        break

    reports = await asyncio.get_running_loop().run_in_executor(
        None, feedback.list_reports, set_no, 20)
    name = None
    note = None
    if unit_meta is not None:
        name = unit_meta.get("name")
        note = unit_meta.get("note")
    return JSONResponse({
        "set_no": set_no,
        "unit": f"AM {set_no}",
        "labels": labels,
        # "we have no record of this set" is a real answer and is said plainly.
        # It is NOT the same as "this set does not exist" -- recording started
        # days ago and a unit stabled since then would look identical.
        "known": bool(labels) or live is not None,
        "archive": stats,
        "live": live,
        "reports": reports,
        "ts": d.get("ts"),
        "name": name,
        "note": note,
    })


# ---------------------------------------------------------------- accounts + ride verification
_FLEET_COOKIE = "fleet_session"
_FLEET_MAX_ACCURACY_M = float(os.environ.get("FLEET_MAX_ACCURACY_M", "50"))
_FLEET_MAX_DISTANCE_M = float(os.environ.get("FLEET_MAX_DISTANCE_M", "75"))
_FLEET_MIN_RIDE_S = 45
_FLEET_MAX_SAMPLE_GAP_S = 15
# Ride matcher tolerances (2026-12-08, Matt: "focus more on making it work than
# preventing cheating"). The rider picks the train from the candidate list, so
# a generous matcher that sometimes offers two trains beats one that silently
# rejects a real ride. See docs/ride_verification.md.
_MATCH_BASE_M = 150.0          # covered sample hit: base + phone accuracy + slack
_MATCH_RATIO = 0.6             # share of COVERED samples that must hit
_MATCH_EXTRA_CAP_M = 500.0     # cap on the dead-reckoning slack
_MATCH_SPEED_FLOOR_MPS = 15.0  # slack speed once >10 s from the fix (a stationary
                               # fix says nothing about how fast it pulled away)
_MATCH_COVER_MARGIN_S = 10.0   # a sample is "covered" up to newest fix + this
_MATCH_MIN_COVERED = 5         # covered samples needed to judge on coverage alone
_MATCH_MIN_COVERED_SPAN_S = 8.0
_MATCH_UNCOVERED_BASE_M = 300.0  # uncovered sample only has to not contradict
_MATCH_UNCOVERED_RATIO = 0.6
_MATCH_ANCHOR_M = 500.0        # few covered: newest fix near the phone's start
_MATCH_ANCHOR_HEADING = 60.0
_POSITION_HISTORY: dict[int, list[dict]] = {}
_RIDE_TOKENS: dict[str, dict] = {}


def _fleet_user(request: Request):
    return auth.user_for_session(request.cookies.get(_FLEET_COOKIE))


@app.post("/api/auth/request")
async def api_auth_request(request: Request) -> JSONResponse:
    if not auth.allow_rate("auth-ip:" + _bucket(client_ip(request)), 5, 3600):
        return JSONResponse({"error": "too many sign-in requests, try later"}, status_code=429,
                            headers={"Cache-Control": "no-store"})
    generic = JSONResponse({"ok": True, "message": "If the account details are valid, a sign-in link was sent."},
                           headers={"Cache-Control": "no-store"})
    # Input validation and delivery are separate try blocks on purpose:
    # ssl.SSLCertVerificationError (and other ssl errors) subclass ValueError,
    # so a single `except ValueError` swallowed real delivery failures as if
    # the address were malformed, with no operator diagnostic at all.
    try:
        body = await request.json()
        email = auth.canonical_email(body.get("email") if isinstance(body, dict) else None)
    except ValueError:
        return generic
    if not auth.allow_rate("auth-email:" + auth._hash(email), 3, 3600):
        return JSONResponse({"error": "too many sign-in requests, try later"}, status_code=429,
                            headers={"Cache-Control": "no-store"})
    try:
        raw = auth.create_magic_link(email)
        auth.send_magic_link(email, raw, str(request.base_url))
    except Exception as exc:  # noqa: BLE001
        # Same generic answer to the client. The log names only the failure
        # class: SMTP exception text can carry the recipient address, and a
        # traceback can carry the link, so neither is logged.
        LOG.warning("magic-link delivery failed: %s", auth.delivery_failure_class(exc))
    return generic


@app.post("/api/auth/consume")
async def api_auth_consume(request: Request) -> JSONResponse:
    if not auth.allow_rate("redeem-ip:" + _bucket(client_ip(request)), 10, 3600):
        return JSONResponse({"error": "too many redemption attempts, try later"}, status_code=429,
                            headers={"Cache-Control": "no-store"})
    try:
        body = await request.json()
    except Exception:
        body = {}
    result = auth.consume_magic_link(body.get("token") if isinstance(body, dict) else None)
    if not result:
        return JSONResponse({"error": "invalid or expired sign-in link"}, status_code=400,
                            headers={"Cache-Control": "no-store"})
    uid, session = result
    row = auth.user_for_session(session)
    response = JSONResponse({"ok": True, "needs_username": not row["username"]}, headers={"Cache-Control": "no-store"})
    response.set_cookie(_FLEET_COOKIE, session, max_age=auth.SESSION_TTL,
                        httponly=True, secure=os.environ.get("FLEET_COOKIE_SECURE", "1") != "0",
                        samesite="lax", path="/")
    return response


@app.get("/auth/consume")
async def auth_consume_page() -> Response:
    return Response("Use the sign-in link from the email.", status_code=405,
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/api/auth/me")
async def api_auth_me(request: Request) -> JSONResponse:
    user = _fleet_user(request)
    if not user:
        return JSONResponse({"authenticated": False, "username": None,
                             "needs_username": False, "rides": 0, "rank": None, "owner": False})
    with auth._conn() as c:
        rides = c.execute("SELECT COUNT(DISTINCT set_no) FROM fleet_ride WHERE user_id=?", (user["id"],)).fetchone()[0]
        ranked = c.execute("""SELECT u.id, COUNT(DISTINCT r.set_no) n FROM fleet_user u
          LEFT JOIN fleet_ride r ON r.user_id=u.id WHERE u.username IS NOT NULL
          GROUP BY u.id ORDER BY n DESC, u.username_cf ASC""").fetchall()
    rank = next((i for i, r in enumerate(ranked, 1) if r["id"] == user["id"]), None) if user["username"] else None
    return JSONResponse({"authenticated": True, "username": user["username"],
                         "needs_username": not bool(user["username"]), "rides": int(rides), "rank": rank,
                         "owner": bool(user["username"] and user["username"].casefold() == auth.OWNER_USERNAME.casefold())})


@app.get("/api/auth/rides")
async def api_auth_rides(request: Request) -> JSONResponse:
    """The signed-in user's last ten verified rides; never coordinates."""
    user = _fleet_user(request)
    if not user:
        return JSONResponse({"authenticated": False, "rides": []}, status_code=401)
    with auth._conn() as c:
        rows = c.execute("SELECT set_no, verified_at FROM fleet_ride WHERE user_id=? ORDER BY verified_at DESC LIMIT 10", (user["id"],)).fetchall()
    return JSONResponse({"authenticated": True, "rides": [{"set_no": int(r["set_no"]), "created_at": int(r["verified_at"])} for r in rows]})


@app.post("/api/auth/username")
async def api_auth_username(request: Request) -> JSONResponse:
    user = _fleet_user(request)
    if not user:
        return JSONResponse({"error": "sign in required"}, status_code=401)
    if not auth.allow_rate("username-user:" + str(user["id"]), 5, 86400):
        return JSONResponse({"error": "too many username changes, try later"}, status_code=429)
    try:
        body = await request.json()
        name = auth.set_username(user["id"], body.get("username"))
    except ValueError as exc:
        msg = str(exc)
        if "already taken" in msg: msg = "that username is already taken"
        elif "reserved" in msg: msg = "that username is reserved"
        else: msg = "invalid username: " + msg
        return JSONResponse({"error": msg}, status_code=400)
    return JSONResponse({"ok": True, "username": name, "needs_username": False})


@app.post("/api/auth/logout")
async def api_auth_logout(request: Request) -> JSONResponse:
    auth.revoke_session(request.cookies.get(_FLEET_COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(_FLEET_COOKIE, path="/")
    return response


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return _haversine_m(lat1, lon1, lat2, lon2)


def _bearing_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _finite_gps_values(*values: float) -> bool:
    """Reject IEEE NaN and infinities before any range comparison."""
    return all(math.isfinite(float(value)) for value in values)


def _movement_matches(samples: list[tuple], target_speed_kmh, target_bearing) -> bool:
    """Retained only for callers of the pre-rework helper; verification no longer uses it."""
    if target_speed_kmh is None or target_bearing is None or float(target_speed_kmh) < 7.2:
        return False
    target_mps = float(target_speed_kmh) / 3.6
    tolerance = max(3.0, target_mps * 0.25)
    return all(abs(s[4] - target_mps) <= tolerance and _bearing_diff(s[5], float(target_bearing)) <= 25.0 for s in samples)


def _record_position_history(data: dict) -> None:
    """Keep only server-side feed positions, never phone coordinates.

    A coupled service has one display lead but AT publishes a GPS fix for each
    physical set.  Ride verification must follow the set the rider selected,
    not copy the lead's fix to its partner: the two ends can be separated by a
    full train length (or briefly carry fixes of different ages).
    """
    now = float(data.get("ts") or time.time())
    trains = {t.get("id"): t for t in data.get("trains", [])}
    trains_by_set = {}
    for train in trains.values():
        set_no = feedback.set_number(train.get("unit"))
        if set_no is not None:
            trains_by_set[set_no] = train
    for service in data.get("services", []):
        lead = trains.get(service.get("lead_id")) or {}
        sets = [int(x) for x in service.get("set_nos", []) if str(x).isdigit()]
        if not sets:
            continue
        for sn in sets:
            # Do not borrow the displayed lead's location when AT omitted this
            # set's own fix. A missing fix is a miss, not evidence for a ride.
            train = trains_by_set.get(sn)
            if train is None or train.get("lat") is None or train.get("lon") is None:
                continue
            try:
                fix_age = min(120.0, max(0.0, float(train.get("fix_age_s", 0))))
            except (TypeError, ValueError, OverflowError):
                fix_age = 0.0
            item = {"feed_ts": now - fix_age, "lat": float(train["lat"]), "lon": float(train["lon"]),
                    "speed_kmh": train.get("speed_kmh"), "bearing": train.get("bearing"),
                    # Service metadata remains service-level, as it was before.
                    "line": lead.get("line") or train.get("line"),
                    "destination": lead.get("dest") or lead.get("to") or train.get("dest") or train.get("to"),
                    "consist": sets, "units": list(service.get("units") or [])}
            history = _POSITION_HISTORY.setdefault(sn, [])
            if not history or history[-1]["feed_ts"] != item["feed_ts"]:
                history.append(item)
            _POSITION_HISTORY[sn] = history[-60:]
    cutoff = now - 900
    for sn in list(_POSITION_HISTORY):
        _POSITION_HISTORY[sn] = [x for x in _POSITION_HISTORY[sn] if x["feed_ts"] >= cutoff]
        if not _POSITION_HISTORY[sn]:
            del _POSITION_HISTORY[sn]


def _parse_samples(body) -> list[dict]:
    raw = body.get("samples") if isinstance(body, dict) else None
    if not isinstance(raw, list) or len(raw) < 4 or len(raw) > 600:
        raise ValueError("too_short")
    out = []
    for s in raw:
        ts = float(s["timestamp"]); ts = ts / 1000 if ts > 10_000_000_000 else ts
        lat, lon, acc = float(s["lat"]), float(s["lon"]), float(s["accuracy"])
        if not _finite_gps_values(ts, lat, lon, acc) or not (-90 <= lat <= 90 and -180 <= lon <= 180) or acc < 0:
            raise ValueError("poor_accuracy")
        out.append({"timestamp": ts, "lat": lat, "lon": lon, "accuracy": acc,
                    "speed": s.get("speed"), "heading": s.get("heading")})
    out.sort(key=lambda x: x["timestamp"])
    return out


def _interpolate(hist: list[dict], ts: float) -> dict | None:
    if not hist: return None
    hist = sorted(hist, key=lambda x: x["feed_ts"])
    def project(point, seconds, velocity_points):
        speed = point.get("speed_kmh")
        bearing = point.get("bearing")
        try:
            speed = float(speed); bearing = float(bearing)
            if not (_finite_gps_values(speed, bearing) and speed >= 0): raise ValueError
            mps = speed / 3.6
        except (TypeError, ValueError, OverflowError):
            if not velocity_points: return None
            a, b = velocity_points
            dt = b["feed_ts"] - a["feed_ts"]
            if dt <= 0: return None
            dy = (b["lat"] - a["lat"]) * 111_320.0
            dx = (b["lon"] - a["lon"]) * 111_320.0 * math.cos(math.radians(a["lat"]))
            mps = math.hypot(dx, dy) / dt
            bearing = math.degrees(math.atan2(dx, dy)) % 360.0
        distance = mps * seconds
        lat = point["lat"] + distance * math.cos(math.radians(bearing)) / 111_320.0
        cos_lat = max(0.1, abs(math.cos(math.radians(point["lat"]))))
        lon = point["lon"] + distance * math.sin(math.radians(bearing)) / (111_320.0 * cos_lat)
        return {**point, "lat": lat, "lon": lon, "_extrapolated_s": abs(seconds), "_speed_mps": mps}
    if ts < hist[0]["feed_ts"]:
        seconds = hist[0]["feed_ts"] - ts
        return project(hist[0], -seconds, hist[:2]) if seconds <= 90 else None
    if ts > hist[-1]["feed_ts"]:
        seconds = ts - hist[-1]["feed_ts"]
        return project(hist[-1], seconds, hist[-2:]) if seconds <= 90 else None
    for a, b in zip(hist, hist[1:]):
        if a["feed_ts"] <= ts <= b["feed_ts"]:
            f = (ts-a["feed_ts"]) / max(0.001, b["feed_ts"]-a["feed_ts"])
            return {**a, "lat": a["lat"]+(b["lat"]-a["lat"])*f, "lon": a["lon"]+(b["lon"]-a["lon"])*f, "_extrapolated_s": 0.0}
    return None


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dy = (lat2 - lat1) * 111_320.0
    dx = (lon2 - lon1) * 111_320.0 * math.cos(math.radians(lat1))
    return math.degrees(math.atan2(dx, dy)) % 360.0


def _train_heading(hist: list[dict]) -> float | None:
    """Direction of travel from this set's OWN recent fixes, newest first.

    A stationary AT fix reports bearing 0 (north) and speed 0, so its bearing is
    meaningless; use the last moving fix, else the last real displacement.
    """
    for p in reversed(hist):
        try:
            speed = float(p.get("speed_kmh")); bearing = float(p.get("bearing"))
        except (TypeError, ValueError, OverflowError):
            continue
        if _finite_gps_values(speed, bearing) and speed >= 7.2:
            return bearing % 360.0
    for a, b in zip(reversed(hist[:-1]), reversed(hist[1:])):
        if _distance_m(a["lat"], a["lon"], b["lat"], b["lon"]) >= 20:
            return _bearing_deg(a["lat"], a["lon"], b["lat"], b["lon"])
    return None


def _phone_heading(samples: list[dict]) -> float:
    """Direction from the first sample to the first one 100 m away (else the last)."""
    a = samples[0]
    b = next((s for s in samples if _distance_m(a["lat"], a["lon"], s["lat"], s["lon"]) >= 100), samples[-1])
    return _bearing_deg(a["lat"], a["lon"], b["lat"], b["lon"])


def _slack_m(p: dict) -> float:
    """Extra tolerance for a dead-reckoned feed position.

    Past 10 s of extrapolation the speed is floored: a train sitting at a
    platform reports speed 0, then pulls away while the feed is still catching
    up, so a zero-speed projection must not mean zero tolerance.
    """
    extrap = p.get("_extrapolated_s", 0.0) or 0.0
    speed = p.get("_speed_mps", 0.0) or 0.0
    if extrap > 10:
        speed = max(speed, _MATCH_SPEED_FLOOR_MPS)
    return min(_MATCH_EXTRA_CAP_M, 0.15 * extrap * speed)


def _match_set(samples: list[dict], hist: list[dict]) -> dict:
    """Judge one set's OWN history against the phone track, by covered time.

    A sample is *covered* when its timestamp lies inside this set's feed
    history (oldest fix - margin .. newest fix + margin). Only covered samples
    are scored for the hit ratio. AT fixes trail the phone by 15-35 s, so the
    newest samples are usually *uncovered*: they are dead-reckoned and only have
    to not contradict the projection (a generous radius); they are never hits
    the ride needs. Returns a dict with ``basis`` in
    {"covered", "anchor", "lagging", "miss"}.
    """
    hist = sorted(hist, key=lambda x: x["feed_ts"])
    lo = hist[0]["feed_ts"] - _MATCH_COVER_MARGIN_S
    hi = hist[-1]["feed_ts"] + _MATCH_COVER_MARGIN_S
    hits = 0; covered = []; distances = []; unc_n = 0; unc_ok = 0
    for s in samples:
        p = _interpolate(hist, s["timestamp"])
        if lo <= s["timestamp"] <= hi:
            covered.append(s["timestamp"])
            if p is None:
                continue
            d = _distance_m(s["lat"], s["lon"], p["lat"], p["lon"])
            distances.append(d)
            hits += d <= _MATCH_BASE_M + s["accuracy"] + _slack_m(p)
        elif p is not None:
            # Beyond 90 s of dead reckoning there is no projection: no evidence
            # either way, so the sample is neither a hit nor a contradiction.
            unc_n += 1
            d = _distance_m(s["lat"], s["lon"], p["lat"], p["lon"])
            extrap = p.get("_extrapolated_s", 0.0) or 0.0
            reach = min(_MATCH_EXTRA_CAP_M, 0.5 * extrap * max(p.get("_speed_mps", 0.0) or 0.0, _MATCH_SPEED_FLOOR_MPS))
            unc_ok += d <= _MATCH_UNCOVERED_BASE_M + s["accuracy"] + reach
    n_cov = len(covered)
    ratio = hits / n_cov if n_cov else 0.0
    mean = sum(distances) / len(distances) if distances else float("inf")
    consistent = unc_n == 0 or unc_ok / unc_n >= _MATCH_UNCOVERED_RATIO
    out = {"ratio": ratio, "mean": mean, "covered": n_cov, "hits": hits}
    if not consistent:
        return {**out, "basis": "miss"}
    if n_cov >= _MATCH_MIN_COVERED and covered[-1] - covered[0] >= _MATCH_MIN_COVERED_SPAN_S:
        return {**out, "basis": "covered" if ratio >= _MATCH_RATIO else "miss"}
    # Too little feed evidence overlaps the ride yet. Whatever IS covered must
    # still agree; then the newest fix must sit near where the phone started and
    # the train must be heading the same way.
    if n_cov and ratio < _MATCH_RATIO:
        return {**out, "basis": "miss"}
    last = hist[-1]
    anchor = min(_distance_m(s["lat"], s["lon"], last["lat"], last["lon"]) for s in samples[:5])
    heading = _train_heading(hist)
    out["anchor_m"] = anchor
    if anchor <= _MATCH_ANCHOR_M and heading is not None \
            and _bearing_diff(heading, _phone_heading(samples)) <= _MATCH_ANCHOR_HEADING:
        return {**out, "basis": "anchor", "mean": anchor if not distances else mean}
    # Near the phone but not provable yet: more feed polls will settle it.
    return {**out, "basis": "lagging" if anchor <= 2 * _MATCH_ANCHOR_M else "miss"}


def _match(samples: list[dict], restricted: int | None = None) -> tuple[str, list[dict]]:
    span = samples[-1]["timestamp"] - samples[0]["timestamp"]
    if span < 15: return "too_short", []
    if any(b["timestamp"]-a["timestamp"] > 15 for a,b in zip(samples, samples[1:])): return "gaps", []
    if sorted(s["accuracy"] for s in samples)[len(samples)//2] > 50: return "poor_accuracy", []
    net = _distance_m(samples[0]["lat"], samples[0]["lon"], samples[-1]["lat"], samples[-1]["lon"])
    # 50 m (was 100 m): a train pulling out of a platform covers only ~60 m in
    # its first 20 s, and that is exactly when riders start matching. Never
    # below twice the median GPS accuracy, so jitter alone is not movement.
    if net < max(50.0, 2 * sorted(s["accuracy"] for s in samples)[len(samples)//2]): return "not_moving", []
    if not _POSITION_HISTORY: return "no_live_data", []
    candidates = []; lagging = False
    for sn, hist in _POSITION_HISTORY.items():
        if restricted is not None and sn != restricted: continue
        if not any(samples[0]["timestamp"] - 90 <= p["feed_ts"] <= samples[-1]["timestamp"] + 60 for p in hist):
            continue
        m = _match_set(samples, hist)
        lagging = lagging or m["basis"] == "lagging"
        if m["basis"] in {"covered", "anchor"}:
            ratio = m["ratio"]; mean_distance = m["mean"]
            p = max(hist, key=lambda x: x["feed_ts"])
            consist = p.get("consist", [sn])
            units = p.get("units", [])
            label = next((units[i] for i, x in enumerate(consist) if x == sn and i < len(units)), None)
            candidates.append({"set_no": sn, "unit_label": label or f"AMP {sn}", "line": p.get("line"),
                               "destination": p.get("destination"), "coupled_with": [x for x in consist if x != sn],
                               "match": {"ratio": round(ratio, 2), "basis": m["basis"], "covered": m["covered"]},
                               "_mean": mean_distance, "_strong": m["basis"] == "covered",
                               "_order": consist.index(sn) if sn in consist else 0, "_group": tuple(consist)})
    if not candidates: return ("awaiting_feed" if lagging else "no_train_nearby"), []
    groups = {}
    for candidate in candidates:
        groups.setdefault(candidate["_group"], []).append(candidate)
    ordered = []
    # Judged-on-coverage first, then best ratio, then mean distance (tie-break).
    for group in sorted(groups.values(), key=lambda g: (not g[0]["_strong"], -g[0]["match"]["ratio"], g[0]["_mean"])):
        ordered.extend(sorted(group, key=lambda x: x["_order"]))
    for candidate in ordered:
        for k in ("_mean", "_order", "_group", "_strong"):
            candidate.pop(k, None)
    return "ok", ordered


_REASONS = {"too_short":"ride must cover at least 45 seconds", "gaps":"location samples have gaps over 15 seconds",
 "poor_accuracy":"GPS accuracy is too poor", "not_moving":"the track does not show enough movement",
 "no_train_nearby":"no live train matches this track", "no_live_data":"live train data is unavailable",
 "awaiting_feed":"live train data has not caught up with this ride yet — try again in a minute"}
_PROBE_MESSAGE = "Matching to live train data — can take up to a minute. Keep this screen open."


async def _verify(request: Request, restricted: int | None = None) -> JSONResponse:
    user = _fleet_user(request)
    if not user: return JSONResponse({"ok":False,"reason":"not_signed_in","message":"sign in required"}, status_code=401)
    try: body = await request.json()
    except (TypeError, ValueError, json.JSONDecodeError): body = {}
    final = bool(body.get("final", True)) if isinstance(body, dict) else True
    bucket = "ride-user:" + str(user["id"]) if final else "ride-probe:" + str(user["id"])
    limit = 20 if final else 240
    if not auth.allow_rate(bucket, limit, 3600): return JSONResponse({"ok":False,"reason":"rate_limited","message":"too many ride submissions, try later"}, status_code=429)
    try: samples = _parse_samples(body)
    except (TypeError, KeyError, ValueError, OverflowError) as exc:
        reason = str(exc) if str(exc) in {"too_short", "poor_accuracy"} else "poor_accuracy"
        return JSONResponse({"ok":False,"reason":reason,"message":_REASONS.get(reason, "invalid location samples")}, status_code=400)
    reason, candidates = _match(samples, restricted)
    if reason != "ok":
        if not final and reason in {"too_short", "not_moving", "no_train_nearby", "awaiting_feed", "no_live_data"}:
            return JSONResponse({"ok":False,"reason":"need_more","underlying":reason,"message":_PROBE_MESSAGE})
        return JSONResponse({"ok":False,"reason":reason,"message":_REASONS[reason]}, status_code=400)
    raw = secrets.token_urlsafe(32)
    _RIDE_TOKENS[auth._hash(raw)] = {"user_id": user["id"], "sets": {x["set_no"] for x in candidates}, "start": samples[0]["timestamp"], "end": samples[-1]["timestamp"], "expires": time.time()+600, "samples": len(samples), "max_accuracy": max(s["accuracy"] for s in samples)}
    return JSONResponse({"ok":True,"token":raw,"candidates":candidates})


@app.post("/api/ride/verify")
async def api_ride_verify(request: Request) -> JSONResponse:
    return await _verify(request)


@app.post("/api/ride/confirm")
async def api_ride_confirm(request: Request) -> JSONResponse:
    user = _fleet_user(request)
    if not user: return JSONResponse({"ok":False,"reason":"not_signed_in","message":"sign in required"}, status_code=401)
    try:
        body = await request.json()
    except (TypeError, ValueError, json.JSONDecodeError):
        body = None
    if not isinstance(body, dict) or not body.get("token"):
        return JSONResponse({"ok":False,"reason":"invalid_token","message":"verification token is invalid or expired"}, status_code=400)
    key = auth._hash(body["token"]); rec = _RIDE_TOKENS.pop(key, None)
    if not rec or rec["expires"] < time.time() or rec["user_id"] != user["id"]: return JSONResponse({"ok":False,"reason":"invalid_token","message":"verification token is invalid or expired"}, status_code=400)
    try: sn = int(body["set_no"])
    except (KeyError, TypeError, ValueError): return JSONResponse({"ok":False,"reason":"set_not_allowed","message":"that set was not a candidate"}, status_code=400)
    if sn not in rec["sets"]: return JSONResponse({"ok":False,"reason":"set_not_allowed","message":"that set was not a candidate"}, status_code=400)
    ok = auth.record_ride(user["id"], sn, int(rec["start"]), int(rec["end"]), rec["samples"], 0, rec["max_accuracy"])
    return JSONResponse({"ok":True,"already_ridden":not ok,"set_no":sn,"rides":len(auth.ridden_for_user(user["id"]))})


@app.post("/api/fleet/{set_no}/ride")
async def api_fleet_ride(set_no: int, request: Request) -> JSONResponse:
    return await _verify(request, set_no)


@app.delete("/api/fleet/{set_no}/ridden")
async def api_fleet_manual_mark_removed(set_no: int) -> JSONResponse:
    return JSONResponse({"error": "rides are recorded only from GPS verification"}, status_code=405)


@app.get("/api/archive/days")
async def api_archive_days(n: int = 14) -> JSONResponse:
    """Per-day activity for the last `n` days that have data.

    THIS EXISTS BECAUSE /api/archive/day IS SINGULAR AND TAKES `day`, NOT
    `days`. `/api/archive/day?days=14` returns ONE day -- today -- because
    FastAPI ignores an unknown query parameter and `day` then defaults to
    today. Nothing was clipped and no data was missing; the parameter simply
    was not the one that endpoint has. That endpoint answers "how was this
    day, optionally against that day"; nothing answered "what days do we
    have", which is what a history strip needs. So it is a separate route
    rather than a fourth meaning bolted onto `day`.
    """
    a = archive.get()
    if a is None:
        return JSONResponse({"enabled": False, "days": []})
    n = max(1, min(int(n or 14), 400))
    days = await asyncio.get_running_loop().run_in_executor(
        None, a.day_series, n)
    return JSONResponse({"enabled": True, "requested": n,
                         "returned": len(days), "days": days})


@app.get("/api/archive/day")
async def api_archive_day(day: str | None = None,
                          vs: str | None = None) -> JSONResponse:
    """Daily punctuality summary, optionally against another day.

    This exists because answering "how are the scores today vs yesterday"
    previously meant hand-written SQL over SSH. Totals come from the archive,
    and any service alert whose observed lifetime overlaps a flagged hour is
    attached to it, so a bad hour arrives with its cause instead of a shrug.

    Comparison honesty: when two days are compared, both are clipped to the
    SAME hour range, because an in-progress day would otherwise be measured
    against a full one and look artificially good or bad. The clip is
    reported in the response rather than applied silently.
    """
    a = archive.get()
    if a is None:
        return JSONResponse({"enabled": False})
    return JSONResponse(await asyncio.get_running_loop().run_in_executor(
        None, a.day_summary, day, vs))


# ---------------------------------------------------------------- feedback

# Crude per-IP rate limit. This is not security — anyone determined can get
# round it — it exists so one stuck client or bored passer-by can't fill the
# table in an afternoon. Behind Authelia the real gate is the login.
_RATE: dict[str, list] = {}
RATE_N, RATE_WINDOW_S = 10, 600

# The bucket key is a SALTED HASH of the IP, never the IP. The salt is random
# per process and never persisted, so the keys are useless to anyone who gets
# a memory dump, and they cannot be reversed or correlated across restarts.
# A rate limit only needs to know "same sender as before", not who.
_RATE_SALT = secrets.token_bytes(16)


def _bucket(ip: str) -> str:
    return hashlib.blake2b(ip.encode("utf-8", "replace"),
                           key=_RATE_SALT, digest_size=16).hexdigest()


def _rate_ok(ip: str) -> bool:
    """Rate-limit on a hashed bucket key and forget the IP entirely."""
    key = _bucket(ip)
    now = time.time()
    hits = [t for t in _RATE.get(key, []) if now - t < RATE_WINDOW_S]
    # Drop buckets that have fully aged out rather than growing a dict of
    # every visitor forever — expiry is also data minimisation.
    for k in [k for k, v in _RATE.items() if not v or now - v[-1] > RATE_WINDOW_S]:
        if k != key:
            _RATE.pop(k, None)
    _RATE[key] = hits
    if len(hits) >= RATE_N:
        return False
    hits.append(now)
    return True


@app.get("/api/feedback/meta")
async def api_feedback_meta() -> dict:
    """Categories and severities, so the form is built from one source."""
    return {"categories": feedback.CATEGORIES,
            "severities": feedback.SEVERITIES,
            "carriages": feedback.CARRIAGES,
            "car_types": feedback.CAR_TYPES,
            "consists": {str(k): v for k, v in feedback.CONSISTS.items()},
            "max_car": feedback.MAX_CAR,
            "people_categories": sorted(feedback.PEOPLE_CATEGORIES),
            "behaviours": feedback.BEHAVIOURS,
            "clear_min": feedback.CLEAR_MIN,
            "clear_margin": feedback.CLEAR_MARGIN,
            "max_note": feedback.MAX_NOTE}


@app.get("/api/feedback")
async def api_feedback(unit: str | None = None, limit: int = 50) -> dict:
    sn = feedback.set_number(unit) if unit else None
    return {"reports": feedback.list_reports(sn, limit),
            "stats": feedback.stats(_live_trips())}


@app.post("/api/feedback/{report_id}/vote")
async def api_vote(report_id: int, request: Request) -> JSONResponse:
    """Thumbs up/down on an existing report: does it still smell?

    Rate-limited on the same hashed-IP bucket as posting, because a vote is a
    write and the resolve rule is only as good as its resistance to one person
    clearing every report on the network.
    """
    if not _rate_ok(client_ip(request)):
        return JSONResponse({"error": "too many votes, try later"},
                            status_code=429)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "expected JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    try:
        vote = int(body.get("vote"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "vote must be 1 or -1"}, status_code=400)
    try:
        # The token is a random value the browser made up and stores locally.
        # It is never linked to anything identifying; it exists only so the
        # same person cannot vote twice on one report.
        tally = feedback.cast_vote(report_id, str(body.get("token") or ""), vote)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(tally, status_code=200)


@app.get("/api/feedback/summary")
async def api_feedback_summary() -> dict:
    """Per-set totals — what the map uses to badge a train."""
    return {"units": feedback.summary(_live_trips())}


def _trip_for_set(sn: int | None) -> str | None:
    """The trip_id this set is currently running, from our own poll data."""
    if sn is None:
        return None
    for t in ((STATE.get("data") or {}).get("trains") or []):
        if feedback.set_number(t.get("unit")) == sn and t.get("trip_id"):
            return str(t["trip_id"])
    return None


def _service_for_set(sn: int | None) -> dict:
    """The service this unit is running right now, from our own live feed.

    trip_id, route and the unit(s) forming the train. Taken server-side, never
    from the client, so a report cannot claim a service it was not on. A 6-car
    lists both coupled units (AM 402 + AM 701).
    """
    if sn is None:
        return {}
    for t in ((STATE.get("data") or {}).get("trains") or []):
        if feedback.set_number(t.get("unit")) != sn:
            continue
        units = {sn}
        for k in ("partner_set", "service_set"):
            n = feedback.set_number(t.get(k))
            if n:
                units.add(n)
        return {"trip_id": str(t["trip_id"]) if t.get("trip_id") else None,
                "route": t.get("route") or None,
                "service_units": sorted(units)}
    return {}


def _live_trips() -> set | None:
    """trip_ids currently in the realtime feed.

    People reports expire when their journey ends, and a trip leaving this set
    is exactly that event. Returns None while the poller has no data, so a
    cold start does not read as "every service has terminated" and silently
    expire every live report.
    """
    data = STATE.get("data")
    if not data:
        return None
    trains = data.get("trains") or []
    if not trains:
        return None
    return {t.get("trip_id") for t in trains if t.get("trip_id")}


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres. Fine at Auckland's scale."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


# client_ip() returns this when a trusted proxy failed to supply a usable
# client address in the one configured header. Everyone in that state shares
# one (strict) bucket: degraded, but never an identity the client chose.
UNATTRIBUTED_CLIENT = "unattributed-via-proxy"
_PROXY_WARNED: set[str] = set()


def _proxy_warn_once(kind: str, msg: str) -> None:
    if kind not in _PROXY_WARNED:
        _PROXY_WARNED.add(kind)
        LOG.warning(msg)


def client_ip(request: Request) -> str:
    """The visitor's IP, not the proxy's. Fails closed.

    Forwarded identity is honoured only when BOTH are configured:
      FLEET_TRUSTED_PROXY_CIDRS  the exact peer address(es) of the proxy, and
      FLEET_CLIENT_IP_HEADER     the ONE header that proxy sets authoritatively
                                 (behind Cloudflare: cf-connecting-ip).
    From a trusted peer, only that header is read. If it is missing, invalid
    or repeated, the request is UNATTRIBUTED (one shared bucket); there is no
    fallback to Fly-Client-IP or X-Forwarded-For, whose first entry a client
    can forge through Cloudflare. A trusted CIDR list with no header
    configured trusts nothing. Untrusted peers: every header is ignored.

    Trusting a peer is only sound if nothing but the proxy can connect from
    it; see docs/agent_access.md for the ingress checks required first.

    The return value is used only as an input to a salted bucket hash and is
    never logged, stored or returned in a response.
    """
    peer = (request.client.host if request.client else "?") or "?"
    trusted = []
    for raw in os.environ.get("FLEET_TRUSTED_PROXY_CIDRS", "").split(","):
        try:
            trusted.append(ipaddress.ip_network(raw.strip(), strict=False))
        except ValueError:
            pass
    try:
        is_trusted = any(ipaddress.ip_address(peer) in net for net in trusted)
    except ValueError:
        is_trusted = False
    if not is_trusted:
        return peer
    header = os.environ.get("FLEET_CLIENT_IP_HEADER", "").strip().lower()
    if not header:
        _proxy_warn_once("no-header", "FLEET_TRUSTED_PROXY_CIDRS is set but "
                         "FLEET_CLIENT_IP_HEADER is not; forwarded identity ignored")
        return peer
    values = request.headers.getlist(header) if hasattr(request.headers, "getlist") \
        else [v for v in [request.headers.get(header)] if v is not None]
    if len(values) == 1:
        try:
            return str(ipaddress.ip_address(values[0].strip()))
        except ValueError:
            pass
    _proxy_warn_once("bad-header", "trusted proxy request without one valid "
                     "client-IP header; using the shared unattributed bucket")
    return UNATTRIBUTED_CLIENT


def admin_ok(request: Request) -> bool:
    """True if this request carries the admin token.

    If ADMIN_TOKEN is unset the moderation routes are closed entirely rather
    than open — failing open on a public site would let anyone delete reports.
    """
    want = (os.environ.get("ADMIN_TOKEN") or "").strip()
    if not want:
        return False
    got = (request.headers.get("x-admin-token")
           or request.query_params.get("token") or "").strip()
    return secrets.compare_digest(got, want)


@app.post("/api/feedback")
async def api_feedback_post(request: Request) -> JSONResponse:
    ip = client_ip(request)
    if not _rate_ok(ip):
        return JSONResponse({"error": "too many reports from here, try later"},
                            status_code=429)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "expected a JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    # ---- 6-car attribution -------------------------------------------------
    # A 6-car is two coupled sets. If the rider says "car 5" and we have
    # inferred which set is the rear half, the complaint belongs to THAT set,
    # not to whichever half AT happened to attach the trip to. Getting this
    # wrong brands an innocent train, so when the pairing is unknown we file
    # against the known set and mark the report unattributable instead.
    car_pos = body.get("car_pos")
    con = body.get("consist")
    partner = None
    try:
        cp = int(car_pos) if car_pos not in (None, "") else None
    except (TypeError, ValueError):
        cp = None
    if cp and str(con) == "6":
        sn = feedback.set_number(body.get("unit"))
        pairing = _consist_map().get(str(sn)) if sn else None
        if pairing:
            owner = consist.set_for_car(cp, pairing)
            if owner:
                partner = int(owner)
            else:
                # The car is in THIS set's own half. We still resolved which
                # half the rider was in, so the report is attributable — pass
                # the known set as the owner so it is recorded as confirmed
                # rather than "could be either coupled set".
                partner = int(sn)

    svc = _service_for_set(feedback.set_number(body.get("unit")))
    try:
        rec = feedback.add_report(
            unit=body.get("unit"),
            car_type=body.get("car_type"),
            route=svc.get("route"),
            service_units=svc.get("service_units"),
            category=body.get("category"),
            severity=body.get("severity"),
            note=body.get("note"),
            case_ref=body.get("case_ref"),
            occurred_at=body.get("occurred_at"),
            carriage=body.get("carriage"),
            car_pos=car_pos,
            consist=con,
            behaviour=body.get("behaviour"),
            # The trip this set is running right now. Taken from the server's
            # own live feed, never from the client: a browser could send any
            # trip_id and keep a people report alive indefinitely. If the train
            # has no trip (stabled, or not yet assigned) this stays None and
            # the report expires on the clock instead.
            trip_id=svc.get("trip_id"),
            # When we inferred the couple, a car in the rear half is filed
            # against the PARTNER set, which is the physically correct train.
            # See the attribution block above.
            partner_set=partner,
            # No reporter identity is accepted or stored. The `remote-user`
            # header was trustworthy behind Authelia but is attacker-settable
            # on a public deployment, and a name on a public complaint is
            # personal data this app has no need for. Reports are anonymous.
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:                       # don't leak internals to a form
        LOG.exception("feedback insert failed")
        return JSONResponse({"error": "could not save that report"}, status_code=500)
    return JSONResponse({"ok": True, **rec}, status_code=201)


# ---- moderation ----
# Gated on ADMIN_TOKEN. Hiding is the normal action and is reversible; delete
# is for content that must genuinely be gone.

@app.get("/api/consist")
async def api_consist() -> dict:
    """Coupled 6-car services.

    Membership (3 cars vs 6, and which two sets) comes from AT's own
    `serviceinfo/v1/vehicles/byTripId` — the same source behind "6 CAR" on the
    platform displays. Front/rear order is NOT published by anyone, so it is
    inferred from the two halves' positions; see src/consist.py.

    Each entry carries `source` ("at" or "inferred") and `consist_inferred`,
    so no client can mistake a geometric guess for published data.
    """
    couples = _consist_map()
    at_n = sum(1 for v in couples.values() if v.get("source") == "at")
    return {"couples": couples,
            "inferred": at_n == 0,
            "source": "at" if at_n else "inferred",
            "error": STATE.get("consist_error")}


def _consist_map() -> dict:
    """Current pairing table: AT's published units, ordered by geometry.

    AT is asked which units work each live trip (one cached call per trip).
    That decides whether a service is 3 or 6 cars and names both sets. The
    positional inference still runs, because it supplies the front/rear order
    AT does not publish, and because it is the fallback if the unsubscribed
    Journey Planner key is ever revoked.
    """
    trains = (STATE.get("data") or {}).get("trains") or []
    rows = []
    trips = []
    for t in trains:
        sn = feedback.set_number(t.get("unit"))
        if sn is None:
            continue
        # The payload carries speed in km/h; consist.detect() works in m/s
        # (MIN_SPEED = 2.0 m/s). Passing km/h straight through would compare
        # 7.2 against a 2.0 threshold and call stabled stock "moving", or
        # worse, reading a non-existent key would make every speed None and
        # silently detect nothing at all.
        kmh = t.get("speed_kmh")
        rows.append({"set_no": sn, "lat": t.get("lat"), "lon": t.get("lon"),
                     "speed": (kmh / 3.6) if kmh is not None else 0.0,
                     "bearing": t.get("bearing"),
                     "fix_age_s": t.get("fix_age_s"),
                     "trip_id": t.get("trip_id")})
        if t.get("trip_id"):
            trips.append(t["trip_id"])

    inferred = consist.detect(rows)

    by_trip, err = consist_at.units_for_trips(trips)
    STATE["consist_error"] = err
    at_couples = consist_at.couples_from_units(by_trip)
    merged = consist_at.merge(at_couples, inferred)
    # The latch key needs the service's trip id, and only ONE half of a 6-car
    # carries it. Build the lookup from the rows we already assembled, then
    # fill each set's partner's trip in, so either half resolves the same key.
    trip_by_set = {str(r["set_no"]): r.get("trip_id") for r in rows}
    for sn, row in merged.items():
        if not trip_by_set.get(str(sn)):
            trip_by_set[str(sn)] = trip_by_set.get(str(row.get("partner") or ""))
    _apply_order_latch(merged, trip_by_set)
    return merged


def _apply_order_latch(merged: dict, trip_by_set: dict) -> None:
    """Latch a 6-car's order from the best moving sample; hold it until split.

    Front/rear can only be DERIVED while moving — the projection needs a
    direction of travel, and a stationary unit's bearing is noise (a coupled
    pair was observed reporting bearings 21.4 degrees apart while stopped).
    So roughly half of all couples report `position: None` at any instant, and
    a train's order blinks out every time it stops at a platform.

    But the order did not become unknown: the train was moving a moment ago,
    and two sets joined by a Scharfenberg coupler cannot swap ends without
    uncoupling first. So remember it.

    The latch is keyed on (trip_id, both set numbers), NOT on the pair alone.
    At a terminus the same physical pair reverses and front/rear invert with
    no uncoupling, so a pair-keyed memory would serve a confidently wrong
    order for the whole return working. A new trip inherits nothing and must
    earn its own order. Set numbers are in the key too, so a coupling change
    invalidates the entry even mid-trip.

    `order_source` distinguishes a live determination (`"inferred"`) from a
    remembered one (`"latched"`), so the uncertainty stays visible rather than
    being laundered into the same field.
    """
    latch = _latch()
    seen_pairs: set[tuple[str, str]] = set()
    stored = restored = 0

    # Pass 1: bank every live geometric determination.
    for sn, row in merged.items():
        partner = row.get("partner")
        if not partner or row.get("consist") != 6:
            continue
        seen_pairs.add(tuple(sorted((str(sn), str(partner)))))
        if row.get("position") != "front":
            continue        # record each pair once, from the front half
        if latch.observe(trip_by_set.get(str(sn)), str(sn), str(partner),
                         speed_mps=row.get("speed_mps"),
                         brg_diff=row.get("brg_diff"),
                         gap_m=row.get("gap_m"),
                         fix_skew_s=row.get("fix_skew_s")):
            stored += 1

    # Pass 2: fill in pairs that have no order right now but did earlier.
    for sn, row in merged.items():
        partner = row.get("partner")
        if row.get("position") or not partner or row.get("consist") != 6:
            continue
        pos = latch.position_for(str(sn), trip_by_set.get(str(sn)), str(partner))
        if not pos:
            continue
        row["position"] = pos
        row["cars"] = [1, 2, 3] if pos == "front" else [4, 5, 6]
        row["order_source"] = "latched"
        restored += 1

    # A pair that has stopped appearing together has split (or one half has
    # gone off-feed). Drop its remembered order: they are not one train now.
    #
    # Guarded against a feed outage. The consist table is built from per-trip
    # AT calls; if those error, `merged` arrives EMPTY and every pair would
    # look split, wiping the whole store in one poll for no reason. An empty
    # table is never evidence about couplings, so it is ignored. A table with
    # real content is believed, including when it shows only one pair gone —
    # that is exactly what a genuine split looks like, and the cost of being
    # wrong is small (the order is relearned the next time the pair moves).
    known = latch.known_pairs()
    missing = known - seen_pairs
    forgotten = 0
    if not merged and missing:
        LOG.info("order latch: empty consist table, keeping %d remembered "
                 "order(s) rather than reading it as %d splits",
                 len(known), len(missing))
    else:
        for a, b in missing:
            forgotten += latch.forget_pair(a, b)

    latch.save()
    if stored or restored or forgotten:
        LOG.info("order latch: %d stored, %d restored from memory, "
                 "%d forgotten, %s", stored, restored, forgotten,
                 latch.stats())


@app.get("/api/alerts")
async def api_alerts() -> dict:
    """Rail service alerts, split into in-force now vs upcoming.

    Previously unconsumed: AT publishes 161 alerts network-wide, ~12 touching
    rail, and the map silently showed trains running to stations that were
    closed. Rail relevance is matched on route/stop IDS, never on the alert
    text, because station names appear constantly in bus-replacement notices.

    Never 500s: `alerts.fetch()` returns the last good payload with `error`
    set rather than raising, because an alerts outage must not break the map.
    """
    key = live.api_key()
    if not key and not feed_client.enabled():
        return {"now": [], "upcoming": [], "error": "no api key",
                "total_feed": 0, "generated": 0}
    return await alerts.fetch(
        key or "",
        rail_routes=live.RAIL_ROUTE_IDS,
        rail_stop_ids=set(live.STOP_IDS),
        stop_code=live.STOP_IDS,
        station_name=live.station,
    )


@app.get("/api/stations")
async def api_stations() -> dict:
    """Station list for the planner's pickers, deduped across platforms."""
    return {"stations": [{"name": s["name"], "lat": s["lat"], "lon": s["lon"]}
                         for s in journey.stations()]}


def _station_codes(station: str) -> list[str]:
    """The stop_code(s) to ask AT's departures board about.

    Prefers the station's PARENT code, which returns every platform in a single
    call (each row tagged with its own platform). Falls back to the individual
    platform codes if the baked geometry predates `parent_code`.
    """
    par = (live.GEO.get("parent_code") or {}).get(station)
    if par:
        return [str(par)]
    return [str(code) for code, s in (live.GEO.get("stops") or {}).items()
            if journey._base(s.get("name") or "") == station]


def _mark_cancelled(deps: list[dict], checked: bool | None = None) -> int:
    """Flag departures AT has CANCELED or part-cancelled. Returns the count.

    Only matters on the TIMETABLE fallback path: AT's own live board already
    omits cancelled services, but our timetable reconstruction is built from
    the baked GTFS and knows nothing about today, so without this it will
    cheerfully promise a train that AT has already cancelled. Measured on a
    live feed: 14 cancelled trips, one of them rail.

    Matched on `trip_id`, which `board.to_departures()` and
    `journey.departures_at()` both attach.

    Applied ONLY from a current snapshot (_cancellations_checked): a stale or
    day-old list would print a definitive "cancelled by AT" on a trip id that
    repeats every service day (review t_e1046cd2 finding 3). Every surface
    then says the cancellation data could not be checked instead. Where both
    the cancellation and the row carry a service date, they must match.
    """
    if not (_cancellations_checked() if checked is None else checked):
        return 0
    cancels = (STATE.get("data") or {}).get("cancellations") or {}
    if not cancels:
        return 0
    n = 0
    for d in deps:
        c = cancels.get(str(d.get("trip_id") or ""))
        if not c:
            continue
        sd, rd = str(c.get("start_date") or ""), str(d.get("service_date") or "").replace("-", "")
        if sd and rd and sd != rd:
            continue          # same trip id, a different day's service
        if c.get("cancelled"):
            d["cancelled"] = True
            n += 1
        if c.get("skipped"):
            d["skipped_stops"] = [live.station(s) for s in c["skipped"]]
    return n


@app.get("/api/departures")
async def api_departures(station: str, limit: int = 8) -> JSONResponse:
    """Live departure board for one station — what a tap on the map shows.

    Prefers AT's OWN departure board (serviceinfo/v1/departures), which is what
    the platform screens and the AT app show: real expected times, real
    platforms, cancellations already removed. Falls back to our timetable
    reconstruction only when that API is unreachable, and says which one the
    rider is looking at via `source`, because the two deserve different trust.
    """
    return _departure_board(station, limit, rider_risk=True)


def _departure_board(station: str, limit: int, rider_risk: bool) -> JSONResponse:
    """The board behind /api/departures.

    rider_risk=False is the agent path: it never reads rider reports
    (feedback.summary is not called) and attaches only AT's own unit
    assignment, so nothing derived from rider reports is computed for it.
    """
    def annotate(deps: list[dict]) -> None:
        if rider_risk:
            journey.attach_risk(deps, data.get("trains") or [],
                                feedback.summary(_live_trips()),
                                data.get("assignments") or {})
            return
        # Empty report summary: attach_risk then only resolves the AT unit
        # (vehicle feed, else tripupdates assignment) and the variant's real
        # destination. The risk object is dropped; only the unit is kept.
        journey.attach_risk(deps, data.get("trains") or [], {},
                            data.get("assignments") or {})
        for d in deps:
            unit = (d.pop("risk", None) or {}).get("unit")
            if unit:
                d["unit"] = unit

    try:
        codes = _station_codes(station)
        mv, err = board.movements(codes) if codes else ([], "unknown station")
    except Exception as e:  # noqa: BLE001 - never 500 a board
        mv, err = [], type(e).__name__

    data = STATE.get("data") or {}
    geo = live.GEO
    trips = list(geo.get("trips") or {})

    if mv:
        deps = board.to_departures(mv, trips, geo, limit)
        annotate(deps)
        # Belt and braces: AT's live board is supposed to drop cancellations
        # already, so this should be 0. Applied anyway because "supposed to"
        # is not a guarantee, and a cancelled row is worse than a missing one.
        checked = _cancellations_checked()
        _mark_cancelled(deps, checked)
        return JSONResponse({"station": station, "departures": deps,
                             "source": "at-live",
                             "cancellations_checked": checked,
                             "warming": not STATE.get("fetched")})

    # No live board. That is either "nothing is running" (correct at 23:40) or
    # "we could not reach AT" — never conflate the two.
    now = journey.akl_now()
    try:
        deps = journey.departures_at(station, now, limit)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    annotate(deps)
    checked = _cancellations_checked()
    ncanc = _mark_cancelled(deps, checked)
    # `cancellations_checked` false: AT's cancellation list is missing or out
    # of date, so no row is marked cancelled and any row may be (the map and
    # station page say so; review t_e1046cd2 finding 3).
    return JSONResponse({"station": station, "departures": deps,
                         "source": "timetable", "live_error": err,
                         "cancelled_shown": ncanc,
                         "cancellations_checked": checked,
                         "as_of": now.isoformat(),
                         "warming": not STATE.get("fetched")})


@app.get("/api/ferry/terminals")
async def api_ferry_terminals() -> dict:
    """Ferry terminal list, for the map's lazy-loaded layer. See /api/stations."""
    return {"terminals": journey.ferry_terminals()}


# How old a vessel position may be (snapshot age + the fix's own age at poll
# time) and still mark a sailing "live vessel". Same limit live.py uses to
# drop an old fix from the map at poll time.
FERRY_LIVE_FRESH_S = live.MAX_FIX_AGE_S


def _ferry_live_snapshot() -> tuple[str, dict[str, dict]]:
    """("current" | "stale" | "unavailable", {trip_id: vessel}) from STATE.

    Only fixes that are current NOW count: the snapshot must not be flagged
    stale, must be recent, and each vessel's fix must still be within
    FERRY_LIVE_FRESH_S once the snapshot's own age is added (review
    t_e1046cd2 finding 3: a day-old snapshot used to mark today's sailing
    live because GTFS trip ids repeat every service day)."""
    d = STATE.get("data")
    if not isinstance(d, dict) or "ferries" not in d:
        return "unavailable", {}
    try:
        snap_age = time.time() - int(d.get("ts") or 0)
    except (TypeError, ValueError):
        return "stale", {}
    if d.get("stale") or snap_age > FERRY_LIVE_FRESH_S or snap_age < -60:
        return "stale", {}
    fresh: dict[str, dict] = {}
    for f in d.get("ferries") or []:
        tid = f.get("trip_id")
        if not tid:
            continue
        fix = f.get("fix_age_s")
        # The fix's OWN age must be known (review t_8cd0d630 finding 2). A
        # fresh snapshot does not prove a fix inside it is fresh: a vessel
        # position with no vehicle timestamp (live.ferry_positions gives
        # fix_age_s=None) could be any age, so it never marks a sailing
        # live. A small negative age (fix clock slightly ahead of ours) is
        # tolerated, a large one is not a trustworthy observation time.
        if (not isinstance(fix, (int, float)) or isinstance(fix, bool)
                or not math.isfinite(fix) or fix < -60
                or snap_age + fix > FERRY_LIVE_FRESH_S):
            continue
        fresh[str(tid)] = f
    return "current", fresh


def _mark_ferry_live(deps: list[dict]) -> str:
    """Mark a scheduled sailing only when one of its trip ids has a CURRENT
    live vessel fix (on that row's service date, where the feed says which).
    Returns the vessel-position status ("current"/"stale"/"unavailable") so
    every surface can say when positions are out of date.

    Every id on a row is a trip journey.ferry_board() verified runs on that
    service date, so whichever one the vessel reports is a real sailing."""
    status, vessels = _ferry_live_snapshot()
    for dep in deps:
        ids = [str(x) for x in (dep.get("trip_ids") or [])] or [str(dep.get("trip_id") or "")]
        want_day = str(dep.get("service_date") or "").replace("-", "")
        for i in ids:
            v = vessels.get(i)
            if not v:
                continue
            sd = str(v.get("start_date") or "")
            if sd and want_day and sd != want_day:
                continue      # same trip id, another day's sailing
            dep["live"] = True
            dep["trip_id"] = i     # the variant the vessel is actually on
            break
    return status


def _ferry_terminal_code(terminal: str) -> str | None:
    """Terminal display name OR stop_code -> stop_code.

    Same two-sided lookup _station_codes() does for rail: the map and the
    /terminal/{slug} page both hand this a rider-facing name, but
    journey.ferry_departures_at() is keyed on the GTFS stop_code, resolved via
    live.FERRY_GEO['parent_code'] (name -> code), same relationship
    live.GEO['parent_code'] has to rail station names.
    """
    terminals = live.FERRY_GEO.get("terminals") or {}
    if terminal in terminals:
        return terminal
    return (live.FERRY_GEO.get("parent_code") or {}).get(terminal)


@app.get("/api/ferry/departures")
async def api_ferry_departures(terminal: str, limit: int = 8) -> JSONResponse:
    """Ferry terminal departure board — the ferry equivalent of /api/departures.

    Timetable-only, unconditionally: AT's live serviceinfo board has no
    measured ferry coverage (see pages._ferry_departure_html), so this never
    claims a live source it has not verified exists.
    """
    code = _ferry_terminal_code(terminal)
    if not code:
        return JSONResponse({"error": f"unknown ferry terminal: {terminal}"},
                            status_code=404)
    try:
        b = journey.ferry_board(code, journey.akl_now(), limit)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    deps = b["departures"]
    vessels = _mark_ferry_live(deps)
    # `schedule_status` is the board's own verdict: "unavailable" means the
    # baked calendar cannot confirm which sailings run (no rows are sent),
    # never "nothing is running". The map renders `schedule_note` then.
    # `vessel_positions` "stale": live positions are out of date, so no row
    # is marked live (it is NOT evidence that no vessel is running).
    return JSONResponse({"terminal": terminal, "departures": deps,
                         "source": "timetable",
                         "schedule_status": b["status"],
                         "schedule_reason": b["reason"],
                         "schedule_note": b["note"],
                         "service_dates": b["service_dates"],
                         "as_of": b["now"],
                         "vessel_positions": vessels,
                         "live_error": "no live board for ferry terminals"})


@app.get("/api/nearest")
async def api_nearest(lat: float, lon: float) -> dict:
    """Nearest station to a GPS fix.

    The coordinates are used for this one calculation and are NOT logged or
    stored — same rule as visitor IPs. The browser asks the user's permission;
    we just answer the question and forget it.
    """
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return {"error": "coordinates out of range"}
    best, best_m = None, None
    for st in journey.stations():
        if st["lat"] is None or st["lon"] is None:
            continue
        d = _haversine_m(lat, lon, st["lat"], st["lon"])
        if best_m is None or d < best_m:
            best, best_m = st, d
    if best is None:
        return {"error": "no stations with coordinates"}
    return {"station": best["name"], "metres": int(best_m),
            # Auckland's rail network does not reach most of the region. A fix
            # 40 km from any station means the user is nowhere near a train,
            # and silently picking the "nearest" one would be misleading.
            "near": best_m < 2000}


@app.get("/api/journey")
async def api_journey(origin: str, dest: str, limit: int = 4) -> JSONResponse:
    """Direct departures origin -> dest, annotated with pee risk."""
    try:
        res = journey.plan(origin, dest, journey.akl_now(), limit=limit)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    journey.attach_risk(res["departures"],
                        (STATE.get("data") or {}).get("trains") or [],
                        feedback.summary(_live_trips()),
                        (STATE.get("data") or {}).get("assignments") or {})
    res["warming"] = not STATE.get("fetched")
    return JSONResponse(res, status_code=200)


@app.get("/api/admin/reports")
async def api_admin_reports(request: Request, limit: int = 200) -> JSONResponse:
    if not admin_ok(request):
        return JSONResponse({"error": "not authorised"}, status_code=401)
    return JSONResponse({"reports": feedback.list_all(limit),
                         "stats": feedback.stats(_live_trips())})


@app.post("/api/admin/reports/{report_id}/hide")
async def api_admin_hide(report_id: int, request: Request) -> JSONResponse:
    if not admin_ok(request):
        return JSONResponse({"error": "not authorised"}, status_code=401)
    hidden = True
    try:
        body = await request.json()
        if isinstance(body, dict) and "hidden" in body:
            hidden = bool(body["hidden"])
    except Exception:
        pass
    if not feedback.set_hidden(report_id, hidden):
        return JSONResponse({"error": "no such report"}, status_code=404)
    LOG.info("report %s hidden=%s by admin", report_id, hidden)
    return JSONResponse({"ok": True, "id": report_id, "hidden": hidden})


@app.delete("/api/admin/reports/{report_id}")
async def api_admin_delete(report_id: int, request: Request) -> JSONResponse:
    if not admin_ok(request):
        return JSONResponse({"error": "not authorised"}, status_code=401)
    if not feedback.delete_report(report_id):
        return JSONResponse({"error": "no such report"}, status_code=404)
    LOG.info("report %s deleted by admin", report_id)
    return JSONResponse({"ok": True, "id": report_id, "deleted": True})


@app.put("/api/admin/unit/{set_no}")
async def api_admin_unit(set_no: int, request: Request) -> JSONResponse:
    if not admin_ok(request):
        return JSONResponse({"error": "not authorised"}, status_code=401)
    if set_no < 1 or set_no > 9999:
        return JSONResponse({"error": "set_no out of range 1..9999"}, status_code=400)
    a = archive.get()
    if a is None:
        return JSONResponse({"error": "archive unavailable"}, status_code=503)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "expected a JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    name = body.get("name")
    note = body.get("note")
    if name is not None and not isinstance(name, str):
        return JSONResponse({"error": "name must be str or null"}, status_code=400)
    if note is not None and not isinstance(note, str):
        return JSONResponse({"error": "note must be str or null"}, status_code=400)
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, a.set_unit_meta, set_no, name, note)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    row = await asyncio.get_running_loop().run_in_executor(
        None, a.get_unit_meta, set_no)
    if row is None:
        return JSONResponse({"error": "unit not found"}, status_code=404)
    return JSONResponse(dict(row))


@app.get("/admin")
async def admin_page() -> FileResponse:
    return FileResponse(WEB / "admin.html", headers=_SHELL_CACHE)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB / "index.html", headers=_SHELL_CACHE)


@app.get("/robots.txt")
async def robots_txt() -> Response:
    # Cloudflare's managed robots.txt prepends its own content signals; this is
    # the origin part. Everything is crawlable except the admin and API.
    # /api/agent/ is the documented agent API and must stay fetchable: an
    # assistant whose browser honours robots.txt would otherwise refuse the
    # very URLs /llms.txt sends it to. The map's own /api/ stays disallowed.
    body = ("User-agent: *\nAllow: /\nAllow: /llms.txt\nAllow: /api/agent/\n"
            "Disallow: /admin\nDisallow: /api/\n\nSitemap: https://hoki.co.nz/sitemap.xml\n")
    return Response(body, media_type="text/plain")


# ------------------------------------------------- crawlable station/line pages
# Until now the whole site was one URL, so Google could index exactly one page
# and nobody could link to "Britomart". These are server-rendered HTML with
# their own title, description and canonical -- a crawler and a rider on a bad
# connection both get the answer as text, with no Leaflet and no app shell.
#
# Deliberately NOT /train/am-701. A unit page is a page about an AM-class set,
# which is exactly the metadata a rider does not think in; see src/pages.py.
#
# These are the only HTML routes that touch the feedback DB, so they take the
# same no-cache shell policy: a cached page claiming a train is clean while the
# live map warns is worse than no page at all.

async def _station_departures(name: str, checked: bool | None = None) -> tuple[list[dict], str]:
    """Use the same AT board/timetable fallback as /api/departures.

    Cancellations are flagged the same way /api/departures flags them, so a
    timetable-fallback page cannot list a train AT has already cancelled as
    if it were running -- and only from a current snapshot (`checked`).
    """
    try:
        codes = _station_codes(name)
        mv, _err = board.movements(codes) if codes else ([], "unknown station")
    except Exception:
        mv = []
    if mv:
        deps = board.to_departures(mv, list(live.GEO.get("trips") or {}), live.GEO, 6)
        _mark_cancelled(deps, checked)
        return deps, "at-live"
    try:
        deps = journey.departures_at(name, journey.akl_now(), 6)
    except Exception:
        return [], "timetable"
    _mark_cancelled(deps, checked)
    return deps, "timetable"


# How old the live snapshot's cancellation list may be before the timetable
# fallback stops saying "cancellations are marked". The poller refreshes it
# every few seconds when healthy.
CANCELLATIONS_FRESH_S = 300


def _cancellations_checked() -> bool:
    """True when STATE holds a current, non-stale cancellation list.

    Without one, the timetable fallback cannot know whether a listed train is
    cancelled, and the station page says so instead of implying the list was
    checked (review t_35579c71)."""
    d = STATE.get("data")
    if not isinstance(d, dict) or "cancellations" not in d or d.get("stale"):
        return False
    try:
        return time.time() - int(d.get("ts") or 0) <= CANCELLATIONS_FRESH_S
    except (TypeError, ValueError):
        return False


# A crawlable page must not hang on a side channel: alerts get a short budget
# and the page says "could not be loaded" rather than waiting. The read is
# the same cached path as /api/alerts (akl-feed snapshot in production, else
# alerts.fetch()'s 300 s cache shared with the archive loop) -- no new poller.
STATION_ALERTS_TIMEOUT_S = 2.0


async def _station_alerts() -> dict | None:
    try:
        return await asyncio.wait_for(api_alerts(), STATION_ALERTS_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - alerts must never break a station page
        return None


@app.get("/station/{slug}")
async def station_page(slug: str) -> Response:
    # Old/colloquial names 301 to the current slug: Britomart -> Waitemata etc.
    # These are the names people still search, and a 404 would lose exactly
    # the traffic these pages exist to catch.
    want = (slug or "").strip().lower()
    if want in pages.ALIASES:
        return RedirectResponse(f"/station/{pages.ALIASES[want]}", status_code=301)
    st = pages.station_by_slug(slug)
    if not st:
        return Response("Unknown station.", status_code=404,
                        media_type="text/plain")
    checked = _cancellations_checked()
    deps, dep_source = await _station_departures(st["name"], checked)
    body = pages.station_page(st, feedback.summary(_live_trips()), _consist_map(),
                              departures=deps, departure_source=dep_source,
                              alerts=await _station_alerts(),
                              cancellations_checked=checked)
    headers = {"Cache-Control": "max-age=60, must-revalidate"}
    return Response(body, media_type="text/html; charset=utf-8",
                    headers=headers)


@app.get("/station/{slug}/next.txt")
async def station_next_txt(slug: str) -> Response:
    """Keyless plain-text board for browsing assistants (see pages.NEXT_TXT_HEADERS).

    Same departures, cancellations check and caches as /station/{slug}; no
    alerts or feedback reads, so it is cheaper than the page it summarises.
    """
    want = (slug or "").strip().lower()
    if want in pages.ALIASES:
        return RedirectResponse(f"/station/{pages.ALIASES[want]}/next.txt", status_code=301)
    st = pages.station_by_slug(slug)
    if not st:
        known = ", ".join(sorted(pages.station_slug(x["name"]) for x in pages.stations()))
        return Response(f"Unknown station {want!r}. Known stations: {known}\n",
                        status_code=404, media_type="text/plain; charset=utf-8",
                        headers=dict(pages.NEXT_TXT_HEADERS))
    checked = _cancellations_checked()
    deps, dep_source = await _station_departures(st["name"], checked)
    body = pages.station_next_text(st, deps, dep_source, cancellations_checked=checked)
    return Response(body, media_type="text/plain; charset=utf-8",
                    headers=dict(pages.NEXT_TXT_HEADERS))


def _terminal_board(t: dict) -> tuple[dict, str | None]:
    try:
        board_ = journey.ferry_board(t["code"], journey.akl_now(), 6)
    except ValueError:
        board_ = {"status": "unavailable", "reason": "unknown-terminal",
                  "note": journey.FERRY_UNAVAILABLE_NOTE["unknown-terminal"],
                  "now": journey.akl_now().isoformat(), "departures": []}
    return board_, _mark_ferry_live(board_["departures"])


@app.get("/terminal/{slug}/next.txt")
async def terminal_next_txt(slug: str) -> Response:
    t = pages.ferry_terminal_by_slug(slug)
    if not t and pages.terminal_alias(slug):
        return RedirectResponse(f"/terminal/{pages.terminal_alias(slug)}/next.txt", status_code=301)
    if not t:
        known = ", ".join(sorted(pages.terminal_slug(x["name"]) for x in pages.ferry_terminals()))
        return Response(f"Unknown ferry terminal. Known terminals: {known}\n", status_code=404,
                        media_type="text/plain; charset=utf-8", headers=dict(pages.NEXT_TXT_HEADERS))
    board_, _vessels = _terminal_board(t)
    return Response(pages.terminal_next_text(t, board_),
                    media_type="text/plain; charset=utf-8",
                    headers=dict(pages.NEXT_TXT_HEADERS))


@app.get("/terminal/{slug}")
async def terminal_page(slug: str) -> Response:
    t = pages.ferry_terminal_by_slug(slug)
    if not t:
        alias = pages.terminal_alias(slug)   # /terminal/devonport
        if alias:
            return RedirectResponse(f"/terminal/{alias}", status_code=301)
        return Response("Unknown ferry terminal.", status_code=404,
                        media_type="text/plain")
    board_, vessels = _terminal_board(t)
    body = pages.terminal_page(t, departures=board_["departures"], board=board_,
                               vessel_positions=vessels)
    headers = {"Cache-Control": "max-age=60, must-revalidate"}
    return Response(body, media_type="text/html; charset=utf-8",
                    headers=headers)


@app.get("/line/{slug}")
async def line_page(slug: str) -> Response:
    # Colloquial names 301 in: AT through-routes Eastern and Western as one
    # route id, so /line/western redirects rather than rendering a second page
    # with an identical station list (duplicate content). See src/pages.py.
    want = (slug or "").strip().lower()
    if want in pages.LINE_ALIASES:
        return RedirectResponse(f"/line/{pages.LINE_ALIASES[want]}", status_code=301)
    if slug not in pages.LINES:
        return Response("Unknown line.", status_code=404,
                        media_type="text/plain")
    body = pages.line_page(slug, feedback.summary(_live_trips()), _consist_map())
    return Response(body, media_type="text/html; charset=utf-8",
                    headers=_SHELL_CACHE)


def _tt_html(body: str) -> Response:
    # Timetable pages hold no live data (scheduled times from the baked
    # output/timetables.json, which only changes with the image), so they take
    # the shell cache policy rather than the no-cache live-page policy.
    return Response(body, media_type="text/html; charset=utf-8", headers=_SHELL_CACHE)


@app.get("/timetables")
async def timetables_index() -> Response:
    return _tt_html(pages.timetables_index())


@app.get("/line/{slug}/timetable")
async def line_timetable_root(slug: str) -> Response:
    # No page of its own (it would duplicate the line page's timetable
    # section): send it to that section.
    want = (slug or "").strip().lower()
    want = pages.LINE_ALIASES.get(want, want)
    if want not in pages.LINES:
        return Response("Unknown line.", status_code=404, media_type="text/plain")
    return RedirectResponse(f"/line/{want}#timetables", status_code=301)


@app.get("/line/{slug}/timetable/{direction}/{days}")
async def line_timetable(slug: str, direction: str, days: str) -> Response:
    want = (slug or "").strip().lower()
    if want in pages.LINE_ALIASES:
        return RedirectResponse(
            f"/line/{pages.LINE_ALIASES[want]}/timetable/{direction}/{days}", status_code=301)
    if want not in pages.LINES:
        return Response("Unknown line.", status_code=404, media_type="text/plain")
    body = pages.line_timetable_page(want, direction.strip().lower(), days.strip().lower())
    if body is None:
        # Known line, unknown direction/day (e.g. a day group that a newer
        # feed renamed): the line page lists the current ones.
        return RedirectResponse(f"/line/{want}#timetables", status_code=301)
    return _tt_html(body)


@app.get("/ferry/{slug}")
async def ferry_route_page(slug: str) -> Response:
    hit = pages.tt.ferry_by_slug(slug)
    if not hit:
        by_code = pages.tt.ferry_by_code(slug)
        if by_code:  # /ferry/dev -> /ferry/devonport-...
            return RedirectResponse(pages.ferry_url(by_code[1]), status_code=301)
        alias = pages.ferry_alias(slug)   # /ferry/waiheke -> its Downtown route
        if alias:
            return RedirectResponse(alias, status_code=301)
        return Response("Unknown ferry route.", status_code=404, media_type="text/plain")
    return _tt_html(pages.ferry_page(*hit))


# On-time share for /delays. Run the range scan off the event loop and cache
# the completed result so repeat views need not query the archive.
_PUNCT_CACHE: dict = {"at": 0.0, "day": None, "value": None}
PUNCT_TTL_S = 120


async def _punctuality() -> dict | None:
    a = archive.get()
    if a is None:
        return None
    now = journey.akl_now()
    day = now.date().isoformat()
    if _PUNCT_CACHE["day"] == day and time.time() - _PUNCT_CACHE["at"] < PUNCT_TTL_S:
        return _PUNCT_CACHE["value"]
    since = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    try:
        value = await asyncio.get_running_loop().run_in_executor(None, a.trip_punctuality, since)
    except Exception as exc:  # noqa: BLE001 -- a page must not 500 on the archive
        LOG.warning("delays: punctuality query failed: %s", exc)
        value = None
    _PUNCT_CACHE.update(at=time.time(), day=day, value=value)
    return value


@app.get("/delays")
async def delays_page() -> Response:
    data = STATE.get("data")
    fresh = _cancellations_checked()
    body = pages.delays_page(data if isinstance(data, dict) else None,
                             await _station_alerts(), await _punctuality(), fresh)
    # Live page: short shared cache, like the terminal pages.
    return Response(body, media_type="text/html; charset=utf-8",
                    headers={"Cache-Control": "max-age=60, must-revalidate"})


@app.get("/stations")
async def stations_index() -> Response:
    # Station lines come from the baked timetable: static between deploys.
    return _tt_html(pages.stations_index())


@app.get("/day-trips")
async def day_trips_index() -> Response:
    return _tt_html(pages.day_trips_index())


@app.get("/day-trips/{slug}")
async def day_trip(slug: str, date: str = "") -> Response:
    guide = pages.day_trips.GUIDES.get(slug)
    if guide is None:
        return Response("Unknown day trip.", status_code=404, media_type="text/plain")
    day = pages.day_trips.selected_date(date, journey.akl_now().date())
    if day is None:
        return Response("Use a travel date in YYYY-MM-DD format.", status_code=400, media_type="text/plain")
    return Response(pages.day_trip_page(slug, guide, day), media_type="text/html",
                    headers={"Cache-Control": "no-store"})


def _hub_redirect(target: str):
    async def go() -> Response:
        return RedirectResponse(target, status_code=301)
    return go


for _p, _t in pages.HUB_REDIRECTS.items():
    app.add_api_route(_p, _hub_redirect(_t), methods=["GET"], include_in_schema=False)


@app.get("/privacy")
async def privacy() -> Response:
    # Static text: the shell cache policy, like the timetable pages.
    return _tt_html(pages.privacy_page())


@app.get("/sitemap.xml")
async def sitemap_xml() -> Response:
    # Built from the station list and LINES, so a new station in a rebuilt
    # GTFS appears without anyone remembering to edit this.
    return Response(pages.sitemap(), media_type="application/xml")


# ------------------------------------------------------------ agent access
# Read-only agent API + MCP + onboarding. It reads the same cached state and
# helpers as the routes above (no new poller); see src/agent_api.py.
async def _agent_departures(station: str, limit: int) -> tuple[int, dict]:
    # Same board and shared 15 s AT cache as /api/departures, minus rider risk.
    r = _departure_board(station, limit, rider_risk=False)
    return r.status_code, json.loads(r.body)


async def _agent_ferry_departures(terminal: str, limit: int) -> tuple[int, dict]:
    r = await api_ferry_departures(terminal, limit)
    return r.status_code, json.loads(r.body)


agent_api.register(app, agent_api.Context(
    state=lambda: STATE,
    departures=_agent_departures,
    ferry_departures=_agent_ferry_departures,
    stations=journey.stations,
    ferry_terminals=journey.ferry_terminals,
    alerts=api_alerts,
    client_ip=lambda request: client_ip(request),
    bucket=lambda ip: _bucket(ip),
    admin_ok=lambda request: admin_ok(request),
    revision=REVISION,
))


app.mount("/static", StaticFiles(directory=WEB), name="static")


# --------------------------------------------------------------- HEAD support
# Every GET route must also answer HEAD. Starlette's own Route adds HEAD to a
# GET automatically; FastAPI's @app.get does NOT -- it registers methods={"GET"}
# verbatim, so a HEAD request fell through to Starlette's 405 handler.
#
# This is not pedantry about the HTTP spec. Measured in the access log on
# 2026-11-26: a crawler sent `HEAD /sitemap.xml` and got 405 while
# `GET /sitemap.xml` returned 200. Link checkers, uptime monitors and several
# crawlers probe with HEAD before committing to a GET, and a 405 reads as
# "this route does not exist". With hoki.co.nz still being indexed, that is a
# self-inflicted obstacle on the two routes search engines care about most.
#
# Patching the route table (rather than adding methods=["GET", "HEAD"] to
# twenty decorators) means a new @app.get added later cannot forget to do it.
# Starlette drops the body for HEAD itself, so handlers need no changes and
# content-type/content-length stay correct. POST/DELETE-only routes are left
# alone and still return 405, which is the honest answer for them. StaticFiles
# already handled HEAD before this.
_head_added = 0
for _route in app.routes:
    if isinstance(_route, APIRoute) and "GET" in _route.methods \
            and "HEAD" not in _route.methods:
        _route.methods = set(_route.methods) | {"HEAD"}
        _head_added += 1
LOG.info("HEAD enabled on %d GET route(s)", _head_added)



# --------------------------------------------------------------- canonical host
# The reverse proxy preserves the original scheme in one of these headers. Do
# not infer HTTP from an absent header: local probes and direct uvicorn traffic
# must remain usable, and an inferred redirect would loop behind a proxy.
_CANONICAL_DOMAIN = "hoki.co.nz"

def _original_scheme(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-proto", "").strip().lower()
    try:
        cf = json.loads(request.headers.get("cf-visitor", ""))
        cf_scheme = str(cf.get("scheme", "")).lower()
    except (TypeError, ValueError, AttributeError):
        cf_scheme = ""
    # Either trusted proxy signal explicitly saying HTTP is sufficient. This
    # preserves the intended OR semantics if a proxy sends both headers.
    if forwarded == "http" or cf_scheme == "http":
        return "http"
    if forwarded == "https" or cf_scheme == "https":
        return "https"
    return None


def _canonical_target(request: Request) -> str | None:
    host = request.headers.get("host", "").split(":", 1)[0].lower()
    path = request.url.path
    if path.startswith("/api/"):
        return None
    if host == "trains.hoki.co.nz" or (host == _CANONICAL_DOMAIN
                                       and _original_scheme(request) == "http"):
        target = f"https://{_CANONICAL_DOMAIN}{path}"
        if request.url.query:
            target += "?" + request.url.query
        return target
    return None


# --------------------------------------------------------------- access log
# Combined-format request log for self-hosted analytics (GoAccess reads it).
# Disabled unless ACCESS_LOG names a path -- off on Fly, off in development.
# Placed BELOW the canonical redirect so a 301 is recorded as a 301, and
# registered after it so this middleware runs first and sees the real status.
accesslog.init()


@app.middleware("http")
async def _access_log(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path.startswith(("/api/auth/", "/auth/consume", "/api/agent/")):
        response.headers["Cache-Control"] = "no-store"
    accesslog.record(request, response.status_code,
                     response.headers.get("content-length", "-"))
    return response


@app.middleware("http")
async def _canonical_redirect(request: Request, call_next):
    target = _canonical_target(request)
    if target:
        return RedirectResponse(target, status_code=301)
    return await call_next(request)


if __name__ == "__main__":
    import uvicorn
    # access_log off: it recorded a line per request. Those lines carried the
    # Fly proxy address rather than the visitor's, so this is not a leak being
    # closed — it is simply not generating per-request records we never read.
    # Poll results and errors still log, which is all the operational signal
    # this app actually uses.
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8731)),
                log_level="info", access_log=False)
