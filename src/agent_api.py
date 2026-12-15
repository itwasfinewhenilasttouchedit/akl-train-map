"""Hoki's read-only agent API, its MCP endpoint, and agent onboarding routes.

Agents read through the same caches and helpers the public map uses: the
poller's last payload (STATE), the AT station departure board cache (15 s,
shared with /api/departures), the GTFS baked at build time, and the alert
cache (300 s, shared with /api/alerts). There is no new feed loop or poller.

These are NOT cache-only reads. On a cache miss the shared board and alert
helpers fetch from AT exactly as they do for a map visitor, and the result
then serves everyone. So an agent asking for a station nobody has viewed in
the last 15 s causes one upstream board request (bounded by the per-key and
per-account limits below). Vehicles, stations, terminals and ferry
departures never trigger an upstream request.

Agent responses are WHITELISTED, field by field. Rider reports, report-based
risk, accounts, rides and leaderboard data are never included.

Routes (all JSON, all Cache-Control: no-store):
  POST /api/agent/onboard          {agent_name, email}  -> code emailed
  POST /api/agent/verify           {email, code}        -> API key (shown once)
  GET  /api/agent/v1/...           read-only data, Authorization: Bearer <key>
  POST /api/agent/v1/key/rotate    new key, old one revoked
  POST /api/agent/v1/key/revoke    this key stops working
  POST /api/agent/mcp              MCP (Streamable HTTP, JSON responses)
  GET  /llms.txt                   the agent documentation
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import agent_access as aa
import auth
import timetables

LOG = logging.getLogger("akl.agent")
WEB = Path(__file__).resolve().parent.parent / "web"

SITE = "https://hoki.co.nz"
DOCS_URL = SITE + "/llms.txt"
AT_LICENCE_URL = "https://creativecommons.org/licenses/by/4.0/"
AT_DATA_URL = "https://at.govt.nz/about-us/at-data-sources"
AT_API_TERMS_URL = "https://dev-portal.at.govt.nz/api-terms-of-use"
ATTRIBUTION = ("Contains data from Auckland Transport (AT). AT states its open data, "
               "including the GTFS timetable, is licensed CC BY 4.0; real-time data is "
               "obtained from the AT developer portal under AT's API terms of use. "
               "Processed by Hoki (hoki.co.nz), which is not affiliated with or endorsed "
               "by Auckland Transport.")
NOTICE = ("Independent service with no uptime or accuracy guarantee. Do not present "
          "scheduled times as live. Keep this attribution when showing the data to people.")

# Limits. Env-overridable so an abuse spike can be throttled without a deploy.
def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


LIMITS = {
    "onboard_ip_hour": _int_env("AGENT_ONBOARD_IP_HOURLY", 5),
    "onboard_email_hour": _int_env("AGENT_ONBOARD_EMAIL_HOURLY", 3),
    "onboard_email_day": _int_env("AGENT_ONBOARD_EMAIL_DAILY", 6),
    "onboard_global_hour": _int_env("AGENT_ONBOARD_GLOBAL_HOURLY", 30),
    "onboard_global_day": _int_env("AGENT_ONBOARD_GLOBAL_DAILY", 200),
    "verify_ip_hour": _int_env("AGENT_VERIFY_IP_HOURLY", 20),
    "badkey_ip_hour": _int_env("AGENT_BADKEY_IP_HOURLY", 60),
    # Request and rotation caps are per AGENT ACCOUNT (stable across key
    # rotation and re-verification), not per key id: a fresh key must not
    # come with a fresh allowance.
    "key_hour": _int_env("AGENT_KEY_HOURLY", 600),
    "key_day": _int_env("AGENT_KEY_DAILY", 5000),
    "rotate_key_day": _int_env("AGENT_ROTATE_DAILY", 10),
    # Keyless public MCP. Per client-IP bucket AND a global cap: AI platforms
    # call from a few shared servers, so the per-IP cap is generous and the
    # global cap is what bounds load. Every tool reads cached state, never AT.
    "public_ip_hour": _int_env("AGENT_PUBLIC_IP_HOURLY", 1200),
    "public_global_hour": _int_env("AGENT_PUBLIC_GLOBAL_HOURLY", 12000),
}
PUBLIC_MCP_PATH = "/api/agent/public/mcp"
MAX_BODY = 8192
MAX_QUERY_VALUE = 80
NO_STORE = {"Cache-Control": "no-store"}
ONBOARD_MESSAGE = ("If that address can receive email, a verification code is on its way. "
                   "Ask your operator for it, then POST it to /api/agent/verify. "
                   "Codes expire in %d minutes." % max(1, aa.CODE_TTL_S // 60))


def enabled() -> bool:
    """Launch switch, OFF unless AGENT_ACCESS=on is set explicitly.

    A kill switch: off closes onboarding, the keyed API and MCP. /llms.txt
    and the keyless next.txt boards stay up.
    """
    return os.environ.get("AGENT_ACCESS", "off").strip().lower() == "on"


def public_enabled() -> bool:
    """Keyless public MCP: ON unless AGENT_PUBLIC_MCP=off.

    Independent of AGENT_ACCESS. It serves the same public data as the map
    and next.txt, read-only and rate-limited, so it needs no key; this is its
    own kill switch.
    """
    return os.environ.get("AGENT_PUBLIC_MCP", "on").strip().lower() != "off"


@dataclass
class Context:
    """What the agent API needs from the server, injected to avoid a cycle."""
    state: Callable[[], dict]
    # Rider-risk-free board: rows carry AT's unit assignment as "unit" and
    # never a "risk" object (server._agent_departures).
    departures: Callable[[str, int], Awaitable[tuple[int, dict]]]
    ferry_departures: Callable[[str, int], Awaitable[tuple[int, dict]]]
    stations: Callable[[], list]
    ferry_terminals: Callable[[], list]
    alerts: Callable[[], Awaitable[dict]]
    client_ip: Callable[[Request], str]
    bucket: Callable[[str], str]
    admin_ok: Callable[[Request], bool]
    revision: str | None = None
    send_email: Callable[[str, str, str], None] = auth.send_email
    smtp_configured: Callable[[], bool] = auth.smtp_configured


# ------------------------------------------------------------------ shaping
_TRAIN_FIELDS = {
    "trip_id": "trip_id", "unit": "unit", "route": "route", "line": "line",
    "dest": "destination", "origin": "origin", "terminus": "terminus",
    "from": "previous_stop", "to": "next_stop", "platform": "next_platform",
    "eta_s": "next_stop_eta_s", "delay_s": "delay_s", "predicted": "eta_is_live_prediction",
    "lat": "lat", "lon": "lon", "bearing": "bearing", "speed_kmh": "speed_kmh",
    "moving": "moving", "occupancy": "occupancy_status", "fix_age_s": "position_age_s",
    "geometry": "position_method", "in_service": "in_service", "cancelled": "cancelled",
    "skipped_stops": "skipped_stops", "consist": "cars", "partner_set": "coupled_to_set",
}
_FERRY_FIELDS = {
    "trip_id": "trip_id", "vessel": "vessel", "route": "route", "dest": "destination",
    "origin": "origin", "terminus": "terminus", "next_stop": "next_stop", "pier": "pier",
    "eta_s": "next_stop_eta_s", "eta_live": "eta_is_live_prediction",
    "lat": "lat", "lon": "lon", "bearing": "bearing", "speed_kmh": "speed_kmh",
    "occupancy": "occupancy_status", "fix_age_s": "position_age_s",
}
_DEP_FIELDS = {
    "dep": "time", "dep_s": "time_s_since_midnight", "mins_away": "minutes_away",
    "eta_s": "eta_s", "dest": "destination", "route": "route", "platform": "platform",
    "pier": "pier", "live": "live", "scheduled": "scheduled_time", "trip_id": "trip_id",
    "cancelled": "cancelled", "skipped_stops": "skipped_stops",
}


def _pick(row: dict, fields: dict) -> dict:
    return {out: row[k] for k, out in fields.items() if k in row and row[k] is not None}


def _iso(ts: float | int | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat()


def _auckland_date(iso: str | None = None) -> date:
    """The Auckland civil date of `iso` (a board's captured clock), else of
    now. Never the host's date.today(): on a UTC host that is a day behind
    Auckland for 12-13 hours a day (review t_e1046cd2 finding 4)."""
    import journey
    if iso:
        try:
            return datetime.fromisoformat(iso).astimezone(journey.AKL).date()
        except (TypeError, ValueError):
            pass
    return journey.akl_now().date()


def _schedule_meta(as_of: str | None = None) -> dict:
    """GTFS freshness for the Auckland date of `as_of` -- pass the board's own
    captured clock so this metadata and the board's verdict describe the
    same instant."""
    d = timetables.data()
    stale = timetables.is_stale(_auckland_date(as_of)) if d else None
    return {"gtfs_feed_version": d.get("version") or None,
            "gtfs_valid_from": d.get("feed_start") or None,
            "gtfs_valid_to": d.get("feed_end") or None,
            "gtfs_baked_on": d.get("built") or None,
            "schedule_past_end": stale}


def meta(kind: str, source: str, provenance: str, **extra) -> dict:
    """The envelope every agent answer carries: freshness, provenance, terms."""
    out = {"retrieved_at": _iso(time.time()),
           "data_kind": kind, "source": source, "provenance": provenance}
    out.update({k: v for k, v in extra.items()})
    out.update({"attribution": ATTRIBUTION,
                "licence": ("CC BY 4.0 (AT open data)" if kind != "live" else
                            "AT open data (CC BY 4.0 per " + AT_DATA_URL + "), real-time "
                            "via the AT developer portal API terms"),
                "licence_url": AT_LICENCE_URL, "at_data_url": AT_DATA_URL,
                "at_api_terms_url": AT_API_TERMS_URL,
                "notice": NOTICE, "docs": DOCS_URL})
    return out


def _live_meta(ctx: Context) -> dict:
    d = ctx.state().get("data") or {}
    st = ctx.state()
    ts = d.get("ts")
    src = d.get("source")
    return {"feed_source": src,
            "feed_generated_at": d.get("generated") or _iso(ts),
            "data_age_s": (int(time.time()) - int(ts)) if ts else None,
            "upstream_feed_age_s": d.get("feed_age_s"),
            "stale": bool(d.get("stale")) if d else None,
            "warming": not bool(d),
            "last_poll_error": st.get("error"),
            "positions": ("GPS from AT's vehicle-positions feed" if src == "gtfs-realtime"
                          else "interpolated along the track from AT departure predictions (no GPS)"
                          if src == "departures-inference" else None)}


def vehicles(ctx: Context, mode: str = "all", route: str | None = None) -> tuple[int, dict]:
    if not isinstance(mode, str) or (mode or "all").lower() not in ("all", "train", "ferry"):
        return 400, {"error": "mode must be train, ferry or all"}
    mode = (mode or "all").lower()
    if route is not None and (not isinstance(route, str) or len(route) > MAX_QUERY_VALUE):
        return 400, {"error": "route must be a short route code or line name"}
    d = ctx.state().get("data") or {}
    data: dict[str, Any] = {}
    want = (route or "").strip().casefold()
    if mode in ("all", "train"):
        rows = [_pick(t, _TRAIN_FIELDS) for t in d.get("trains") or []]
        if want:
            rows = [r for r in rows if want in (str(r.get("route", "")).casefold(),
                                                str(r.get("line", "")).casefold())]
        data["trains"] = rows
    if mode in ("all", "ferry"):
        rows = [_pick(f, _FERRY_FIELDS) for f in d.get("ferries") or []]
        if want:
            rows = [r for r in rows if want == str(r.get("route", "")).casefold()]
        data["ferries"] = rows
    lm = _live_meta(ctx)
    return 200, {"data": data, "meta": meta(
        "live", lm["feed_source"] or "none",
        "Hoki's server polls AT once every 20 s and caches the result; this is that cache. "
        "Train ETAs are live only where eta_is_live_prediction is true, otherwise "
        "timetable-based. Ferry ETAs are timetable-based unless eta_is_live_prediction "
        "is true. occupancy_status is AT's GTFS-realtime OccupancyStatus enum.",
        **lm)}


def stations(ctx: Context) -> tuple[int, dict]:
    rows = [{"name": s["name"], "lat": s["lat"], "lon": s["lon"]} for s in ctx.stations()]
    return 200, {"data": {"stations": rows}, "meta": meta(
        "reference", "gtfs", "Rail stations from AT's GTFS, baked when this server was built.",
        **_schedule_meta())}


def ferry_terminals(ctx: Context) -> tuple[int, dict]:
    rows = [{"name": t.get("name"), "code": t.get("code"), "lat": t.get("lat"),
             "lon": t.get("lon")} for t in ctx.ferry_terminals()]
    return 200, {"data": {"terminals": rows}, "meta": meta(
        "reference", "gtfs", "Ferry terminals from AT's GTFS, baked when this server was built.",
        **_schedule_meta())}


def _clamp_limit(limit) -> int:
    try:
        return max(1, min(20, int(limit)))
    except (TypeError, ValueError):
        return 8


async def departures(ctx: Context, station: str, limit=8) -> tuple[int, dict]:
    if not isinstance(station, str) or not station.strip() or len(station) > MAX_QUERY_VALUE:
        return 400, {"error": "station is required (a name from /api/agent/v1/stations)"}
    code, body = await ctx.departures(station, _clamp_limit(limit))
    if code != 200:
        return code, {"error": body.get("error") or "unknown station"}
    rows = []
    src = body.get("source")
    for dep in body.get("departures") or []:
        r = _pick(dep, _DEP_FIELDS)
        unit = dep.get("unit")  # AT's unit assignment (vehicle feed / tripupdates)
        if isinstance(unit, str) and unit:
            r["unit"] = unit
        # board.to_departures sets live=True only for a monitored row with an
        # expected time, and then time is that expected time; otherwise time
        # is AT's scheduled time. Timetable-fallback rows are never live, and
        # their time IS the GTFS scheduled departure time, so scheduled_time
        # is that same time: live=false always means time == scheduled_time.
        if src == "at-live":
            r["live"] = bool(r.get("live"))
        else:
            r["live"] = False
            if "time" in r:
                r["scheduled_time"] = r["time"]
            else:
                r.pop("scheduled_time", None)
        rows.append(r)
    if src == "at-live":
        m = meta("live", "at-departure-board",
                 "AT's own station departure board (what platform screens show), from a "
                 "15 s cache shared with hoki.co.nz; a cache miss fetches the board from AT. "
                 "Per row, live=true means AT is tracking a vehicle for that service "
                 "(monitored) and time is AT's real-time expected time; live=false means "
                 "time is AT's scheduled time (no tracked vehicle, or no expected time), "
                 "even if AT supplied an untracked estimate.",
                 cache_max_age_s=15)
    else:
        checked = body.get("cancellations_checked") is True
        m = meta("scheduled", "gtfs-timetable",
                 "AT's live board was unavailable (or returned nothing), so these are "
                 "scheduled times from the baked GTFS timetable. "
                 + ("AT cancellations from a current snapshot are applied. "
                    if checked else
                    "AT's cancellation data is missing or out of date, so NO row is marked "
                    "cancelled and any listed service may have been cancelled. ")
                 + "Not live, whatever any row says.",
                 live_board_error=body.get("live_error"), cancellations_checked=checked,
                 **_schedule_meta(body.get("as_of")))
    return 200, {"data": {"station": body.get("station"), "departures": rows}, "meta": m}


async def ferry_departures(ctx: Context, terminal: str, limit=8) -> tuple[int, dict]:
    if not isinstance(terminal, str) or not terminal.strip() or len(terminal) > MAX_QUERY_VALUE:
        return 400, {"error": "terminal is required (a name or code from /api/agent/v1/ferry/terminals)"}
    code, body = await ctx.ferry_departures(terminal, _clamp_limit(limit))
    if code != 200:
        return code, {"error": body.get("error") or "unknown ferry terminal"}
    rows = []
    for dep in body.get("departures") or []:
        r = _pick(dep, _DEP_FIELDS)
        r["vessel_tracked_live"] = bool(r.pop("live", False))
        rows.append(r)
    # The board's verdict travels with the rows: "unavailable" means the baked
    # calendar cannot confirm which sailings run (rows are withheld), never
    # "nothing is running" (review t_35579c71).
    return 200, {"data": {"terminal": body.get("terminal"), "departures": rows,
                          "schedule_status": body.get("schedule_status") or "ok",
                          "schedule_note": body.get("schedule_note"),
                          "vessel_positions": body.get("vessel_positions")}, "meta": meta(
        "scheduled", "gtfs-timetable",
        "Scheduled sailings from the baked GTFS timetable. AT has no live ferry departure "
        "board; vessel_tracked_live=true only means a vessel is currently reporting GPS "
        "on that exact trip with a timestamped fix recent enough to trust (a fix with no "
        "observation time never counts), not that the time is a live prediction. "
        "vessel_positions 'stale' means live positions are out of date, so no row is "
        "marked tracked.",
        **_schedule_meta(body.get("as_of")))}


async def alerts(ctx: Context) -> tuple[int, dict]:
    body = await ctx.alerts()
    keep = ("now", "upcoming")
    data = {k: body.get(k) or [] for k in keep}
    return 200, {"data": data, "meta": meta(
        "live", "at-service-alerts",
        "AT's GTFS-realtime service alerts touching rail routes or stations, from a "
        "cache shared with hoki.co.nz (up to 300 s; a miss fetches from AT). "
        "'now' = in force; 'upcoming' = announced to start later.",
        generated_at=_iso(body.get("generated")), upstream_error=body.get("error"))}


def status(ctx: Context) -> tuple[int, dict]:
    d = ctx.state().get("data") or {}
    data = {"trains": len(d.get("trains") or []), "ferries": len(d.get("ferries") or []),
            "revision": ctx.revision}
    return 200, {"data": data, "meta": meta(
        "live", (d.get("source") or "none"),
        "Freshness of Hoki's cached live feed and of the baked timetable.",
        **_live_meta(ctx), **_schedule_meta())}


# ------------------------------------------------------------------ MCP
MCP_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
_STR = {"type": "string"}
MCP_TOOLS = [
    {"name": "hoki_status",
     "description": "Freshness of Hoki's live Auckland train/ferry feed and timetable "
                    "(age in seconds, source, GTFS validity). Call first if freshness matters.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "list_vehicles",
     "description": "Live positions of Auckland trains and/or ferries from Hoki's cache "
                    "(polled from Auckland Transport every 20 s): unit, line, destination, "
                    "next stop and ETA, delay, speed, position age.",
     "inputSchema": {"type": "object", "properties": {
         "mode": {"type": "string", "enum": ["all", "train", "ferry"], "default": "all"},
         "route": {"type": "string", "description": "Optional route code (e.g. E-W, STH, DEV) or line name"}},
         "additionalProperties": False}},
    {"name": "list_stations",
     "description": "All Auckland rail stations (name, lat, lon). Use a name for station_departures.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "station_departures",
     "description": "Next train departures at an Auckland rail station. meta.data_kind says "
                    "whether they are live (AT board) or scheduled (timetable fallback).",
     "inputSchema": {"type": "object", "properties": {
         "station": {"type": "string", "description": "Station name, e.g. 'Waitematā' or 'Newmarket'"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8}},
         "required": ["station"], "additionalProperties": False}},
    {"name": "list_ferry_terminals",
     "description": "Auckland ferry terminals (name, code, lat, lon).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ferry_departures",
     "description": "Scheduled ferry sailings from a terminal (timetable only; AT publishes "
                    "no live ferry departure board).",
     "inputSchema": {"type": "object", "properties": {
         "terminal": {"type": "string", "description": "Terminal name or code"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8}},
         "required": ["terminal"], "additionalProperties": False}},
    {"name": "service_alerts",
     "description": "Auckland Transport service alerts affecting rail, in force now and upcoming.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
]
_TOOL_NAMES = {t["name"] for t in MCP_TOOLS}
_TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in MCP_TOOLS}
for _t in MCP_TOOLS:
    for _p in _t["inputSchema"]["properties"].values():
        if _p.get("type") == "string" and "enum" not in _p:
            _p.setdefault("maxLength", MAX_QUERY_VALUE)


def validate_args(name: str, args) -> str | None:
    """Check tool arguments against the tool's advertised inputSchema.

    Covers exactly the JSON Schema subset the tools use: object, properties,
    required, additionalProperties=false, string (enum, maxLength) and
    integer (minimum, maximum). Returns an error message or None.
    """
    schema = _TOOL_SCHEMAS[name]
    if not isinstance(args, dict):
        return "arguments must be an object"
    props = schema.get("properties") or {}
    for key in args:
        if not isinstance(key, str) or key not in props:
            return "unexpected argument %r" % (str(key)[:40],)
    for key in schema.get("required") or []:
        if key not in args:
            return "missing required argument %r" % key
    for key, value in args.items():
        spec = props[key]
        if spec.get("type") == "string":
            if not isinstance(value, str):
                return "%s must be a string" % key
            if "enum" in spec and value not in spec["enum"]:
                return "%s must be one of %s" % (key, ", ".join(spec["enum"]))
            if len(value) > spec.get("maxLength", MAX_QUERY_VALUE):
                return "%s is too long" % key
        elif spec.get("type") == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                return "%s must be an integer" % key
            if value < spec.get("minimum", value) or value > spec.get("maximum", value):
                return "%s must be between %s and %s" % (key, spec.get("minimum"), spec.get("maximum"))
    return None
for _t in MCP_TOOLS:
    _t["annotations"] = {"readOnlyHint": True, "destructiveHint": False,
                         "idempotentHint": True, "openWorldHint": True}


async def call_tool(ctx: Context, name: str, args: dict) -> tuple[int, dict]:
    problem = validate_args(name, args) if name in _TOOL_SCHEMAS else None
    if problem:
        # A tool execution error (isError), not a protocol error, so the model
        # sees what to fix; the schema is in tools/list.
        return 400, {"error": "invalid arguments: " + problem}
    if name == "hoki_status":
        return status(ctx)
    if name == "list_vehicles":
        return vehicles(ctx, str(args.get("mode") or "all"), args.get("route"))
    if name == "list_stations":
        return stations(ctx)
    if name == "station_departures":
        return await departures(ctx, args.get("station"), args.get("limit", 8))
    if name == "list_ferry_terminals":
        return ferry_terminals(ctx)
    if name == "ferry_departures":
        return await ferry_departures(ctx, args.get("terminal"), args.get("limit", 8))
    if name == "service_alerts":
        return await alerts(ctx)
    return 404, {"error": "unknown tool"}


def _rpc_error(rid, code: int, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
                        status_code=status_code, headers=NO_STORE)


def _valid_id(rid) -> bool:
    """JSON-RPC ids here must be a string or an integer (MCP forbids null)."""
    return (isinstance(rid, str) and len(rid) <= 128) or (
        isinstance(rid, int) and not isinstance(rid, bool) and abs(rid) < 2 ** 53)


def initialize_problem(params: dict) -> str | None:
    """Shape check for initialize's REQUIRED params, before any negotiation.

    MCP's InitializeRequest requires protocolVersion (string), capabilities
    (object) and clientInfo (object with string name and version). A
    malformed request is an Invalid-params error; only a WELL-FORMED request
    naming a version this server does not speak is answered with the
    server's preferred version (the spec's negotiation rule).
    """
    if not isinstance(params.get("protocolVersion"), str) or not params["protocolVersion"].strip():
        return "initialize requires protocolVersion (a string)"
    if len(params["protocolVersion"]) > 64:
        return "protocolVersion is too long"
    if not isinstance(params.get("capabilities"), dict):
        return "initialize requires capabilities (an object)"
    info = params.get("clientInfo")
    if not isinstance(info, dict):
        return "initialize requires clientInfo (an object)"
    if not isinstance(info.get("name"), str) or not isinstance(info.get("version"), str):
        return "clientInfo requires name and version (strings)"
    return None


def has_invalid_unicode(value) -> bool:
    """True if any string (object key or value) in decoded JSON is not valid
    Unicode, i.e. holds a lone UTF-16 surrogate.

    Python's json module accepts "\\ud800" escapes and, for bytes input,
    raw surrogate byte sequences, yielding str objects that cannot be encoded
    as UTF-8. Echoing one (a JSON-RPC id, a tool argument) or hashing or
    storing one (an email address) would then raise mid-request. Checked
    once, right after parsing, so every later use sees valid text.
    Iterative, so a deeply nested body cannot exhaust the stack.
    """
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            try:
                v.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return False


def parse_json(raw: bytes):
    """Decode a request body as JSON whose strings are all valid Unicode.

    Raises ValueError on malformed JSON or invalid Unicode."""
    msg = json.loads(raw or b"null")
    if has_invalid_unicode(msg):
        raise ValueError("strings must be valid Unicode")
    return msg


async def handle_mcp(ctx: Context, msg, public: bool = False) -> JSONResponse | Response:
    if has_invalid_unicode(msg):
        return _rpc_error(None, -32700, "parse error: strings must be valid Unicode", 400)
    if isinstance(msg, list):
        return _rpc_error(None, -32600, "batch requests are not supported", 400)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        rid = msg.get("id") if isinstance(msg, dict) else None
        return _rpc_error(rid if _valid_id(rid) else None, -32600, "invalid request", 400)
    method, rid = msg["method"], msg.get("id")
    if "id" not in msg:  # a notification (e.g. notifications/initialized)
        return Response(status_code=202, headers=NO_STORE)
    if not _valid_id(rid):
        return _rpc_error(None, -32600, "id must be a string or an integer", 400)
    if "params" in msg and not isinstance(msg["params"], dict):
        return _rpc_error(rid, -32602, "params must be an object")
    params = msg.get("params") or {}
    if method == "initialize":
        problem = initialize_problem(params)
        if problem:
            return _rpc_error(rid, -32602, problem)
        asked = params["protocolVersion"]
        version = asked if asked in MCP_PROTOCOLS else MCP_PROTOCOLS[0]
        result = {"protocolVersion": version,
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "hoki", "title": "Hoki — Auckland trains & ferries",
                                 "version": (ctx.revision or "dev")[:12]},
                  "instructions": ("Read-only Auckland train and ferry data from hoki.co.nz. "
                                   "Every tool result has meta.data_kind (live / scheduled / "
                                   "reference), freshness and attribution: keep the AT "
                                   "attribution and never present scheduled times as live. "
                                   + ("No key needed on this public endpoint; it is "
                                      "rate-limited. " if public else "")
                                   + "Docs: " + DOCS_URL)}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": MCP_TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            return _rpc_error(rid, -32602, "unknown tool")
        if not isinstance(args, dict):
            return _rpc_error(rid, -32602, "arguments must be an object")
        code, body = await call_tool(ctx, name, args)
        result = {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                  "structuredContent": body, "isError": code != 200}
    else:
        return _rpc_error(rid, -32601, "method not found")
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result}, headers=NO_STORE)


def _media_types(value: str) -> list[str]:
    return [part.split(";", 1)[0].strip().lower() for part in value.split(",") if part.strip()]


_QVALUE = re.compile(r"(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# The representation every MCP response here carries is Content-Type
# "application/json" with NO media-type parameters. RFC 8259 §11 defines no
# charset parameter for application/json, and encoding the bytes as UTF-8
# does not add one to the emitted media type, so a range naming ANY parameter
# (charset=utf-8, profile=..., ...) describes a representation this server
# does not emit and does not match it (review t_b94dc96b).


def _split_unquoted(value: str, sep: str) -> list[str]:
    """Split on `sep` outside RFC 9110 quoted-strings (§5.6.4)."""
    out, buf, quoted, escaped = [], [], False, False
    for ch in value:
        if escaped:
            escaped = False
        elif quoted and ch == "\\":
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif ch == sep and not quoted:
            out.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    out.append("".join(buf))
    return out


def _param_value(raw: str) -> str | None:
    """A parameter value: a token, or a quoted-string with escapes removed."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return re.sub(r"\\(.)", r"\1", raw[1:-1])
    return raw if _TOKEN.fullmatch(raw) else None


def _json_quality(accept: str) -> float:
    """The quality an Accept field gives this server's application/json
    representation (RFC 9110 §§5.2, 12.5.1).

    `accept` is the COMBINED field value: every Accept field line of the
    request joined with ", " (§5.2), so a list split across lines is judged
    exactly as the same list on one line.

    Only media ranges that MATCH the representation count. A range matches
    when its type/subtype covers application/json and it names no media-type
    parameter: the emitted Content-Type has none, so
    'application/json;profile="x"' and 'application/json;charset=utf-8' do
    not match, cannot make plain JSON acceptable, and cannot outrank (or
    exclude, at q=0) a matching range. Among matching ranges the MOST
    SPECIFIC decides, whatever the order or q values: application/json
    beats application/* beats */*, so "*/*, application/json;q=0" refuses
    JSON. Equally specific ranges take the highest q. A range that is
    malformed, whose weight is not a valid qvalue, or that carries more than
    one weight, is ignored.

    The weight is recognized wherever it appears among the parameters, and
    every other parameter, before or after it, is a media-type parameter:
    RFC 9110 §12.5.1 removed the old accept-extension grammar, so
    'application/json;q=0.5;profile="x"' names a profile exactly as
    'application/json;profile="x";q=0.5' does.
    """
    best: tuple[int, float] | None = None  # (specificity level, q)
    for part in _split_unquoted(accept, ","):
        bits = _split_unquoted(part, ";")
        mtype, _, subtype = bits[0].strip().lower().partition("/")
        if not (_TOKEN.fullmatch(mtype) and _TOKEN.fullmatch(subtype)):
            continue
        q: float | None = None
        params: dict[str, str] = {}
        valid = True
        for param in bits[1:]:
            if not param.strip():
                continue  # "parameters" allows empty elements (RFC 9110 §5.6.6)
            key, eq, val = param.partition("=")
            key = key.strip().lower()
            if not eq or not _TOKEN.fullmatch(key):
                valid = False
                break
            if key == "q":
                val = val.strip()
                if q is not None or not _QVALUE.fullmatch(val):
                    valid = False  # invalid or repeated weight
                    break
                q = float(val)
                continue  # parameters after the weight are still parameters
            pval = _param_value(val)
            if pval is None:
                valid = False
                break
            params[key] = pval
        if not valid:
            continue
        if (mtype, subtype) == ("application", "json"):
            level = 3
        elif (mtype, subtype) == ("application", "*"):
            level = 2
        elif (mtype, subtype) == ("*", "*"):
            level = 1
        else:
            continue  # text/event-stream, */json (invalid), ...: no match
        if params:
            continue  # asks for a parameter this representation lacks
        weight = 1.0 if q is None else q
        if best is None or level > best[0]:
            best = (level, weight)
        elif level == best[0]:
            best = (level, max(best[1], weight))
    return best[1] if best else 0.0


def accept_value(request: Request) -> str | None:
    """The request's Accept field: all its field lines combined (RFC 9110
    §5.2), or None when the request has none."""
    lines = request.headers.getlist("accept")
    return ", ".join(lines) if lines else None


def transport_problem(request: Request) -> tuple[int, str] | None:
    """Streamable-HTTP transport checks for every POST, not just initialize.

    - Content-Type must be application/json (415).
    - Accept, when sent and non-empty, must give the application/json
      representation a quality above zero, judged over ALL Accept field
      lines combined by the most specific range that matches it (media
      parameters included); this server never streams, so
      text/event-stream alone cannot be satisfied (406).
    - MCP-Protocol-Version, when sent, must be one this server speaks (400).
      Per the spec an absent header means the client predates it; accepted.
    """
    ctype = _media_types(request.headers.get("content-type") or "")
    if ctype != ["application/json"]:
        return 415, "Content-Type must be application/json"
    accept = accept_value(request)
    if (accept is not None and any(p.strip() for p in _split_unquoted(accept, ","))
            and _json_quality(accept) <= 0):
        return 406, "Accept must allow application/json"
    version = request.headers.get("mcp-protocol-version")
    if version is not None and version.strip() not in MCP_PROTOCOLS:
        return 400, "unsupported MCP-Protocol-Version"
    return None


# ------------------------------------------------------------------ routes
def _json(body: dict, status_code: int = 200, headers: dict | None = None) -> JSONResponse:
    h = dict(NO_STORE)
    h.update(headers or {})
    return JSONResponse(body, status_code=status_code, headers=h)


def _off() -> JSONResponse:
    return _json({"error": "agent access is switched off"}, 503)


class BodyTooLarge(Exception):
    pass


async def read_capped(request: Request, cap: int = MAX_BODY) -> bytes:
    """The request body, read incrementally and abandoned past `cap` bytes.

    Never buffers more than cap + one chunk, with or without Content-Length
    (chunked uploads have none). Raises BodyTooLarge.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > cap:
                raise BodyTooLarge
        except ValueError:
            raise BodyTooLarge from None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            raise BodyTooLarge
    return bytes(buf)


async def _body(request: Request) -> dict | None:
    try:
        raw = await read_capped(request)
        body = parse_json(raw)
    except (BodyTooLarge, ValueError, TypeError, RecursionError):
        return None
    return body if isinstance(body, dict) else None


def _bearer(request: Request) -> str | None:
    h = request.headers.get("authorization") or ""
    scheme, _, value = h.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def _unauthorised(message: str = "missing or invalid API key") -> JSONResponse:
    return _json({"error": message, "docs": DOCS_URL}, 401,
                 {"WWW-Authenticate": 'Bearer realm="hoki-agent"'})


def _authenticate(ctx: Context, request: Request, endpoint: str | None):
    """(key_row, None) or (None, error response).

    Rate limits are charged to the agent ACCOUNT, so rotating or reissuing a
    key does not reset them. Counts usage under `endpoint` on success; pass
    None to count later (MCP names the tool only after parsing)."""
    raw = _bearer(request)
    row = aa.lookup(raw)
    if row is None:
        if not auth.allow_rate("agent-badkey:" + ctx.bucket(ctx.client_ip(request)),
                               LIMITS["badkey_ip_hour"], 3600):
            return None, _json({"error": "too many failed requests, try later"}, 429,
                               {"Retry-After": "3600"})
        return None, _unauthorised()
    if "read" not in (row["scopes"] or "").split():
        return None, _json({"error": "key lacks the read scope"}, 403)
    acct = str(row["account_id"])
    if not auth.allow_rate("agent-acct-h:" + acct, LIMITS["key_hour"], 3600):
        return None, _json({"error": "hourly request limit reached for this agent",
                            "limit": LIMITS["key_hour"]}, 429, {"Retry-After": "600"})
    if not auth.allow_rate("agent-acct-d:" + acct, LIMITS["key_day"], 86400):
        return None, _json({"error": "daily request limit reached for this agent",
                            "limit": LIMITS["key_day"]}, 429, {"Retry-After": "3600"})
    if endpoint is not None:
        _record(row, endpoint)
    return row, None


def _record(row, endpoint: str) -> None:
    try:
        aa.record_use(row["key_id"], endpoint)
    except Exception as exc:  # noqa: BLE001 - accounting must not break reads
        LOG.warning("agent usage accounting failed: %s", type(exc).__name__)


def _purge_once() -> None:
    try:
        aa.purge()
        auth.purge_rate_limits()
    except Exception as exc:  # noqa: BLE001 - retention must not kill the loop
        LOG.warning("agent retention purge failed: %s", type(exc).__name__)


async def purge_loop(interval_s: int = aa.PURGE_INTERVAL_S) -> None:
    """Retention on a timer, independent of onboarding traffic and of the
    AGENT_ACCESS switch (data written while on must still age out when off)."""
    loop = asyncio.get_running_loop()
    while True:
        await loop.run_in_executor(None, _purge_once)
        await asyncio.sleep(max(30, int(interval_s)))


def register(app: FastAPI, ctx: Context) -> None:
    aa.init_db()

    @app.on_event("startup")
    async def _agent_retention() -> None:
        app.state.agent_purge_task = asyncio.create_task(purge_loop())

    @app.get("/llms.txt")
    async def llms_txt() -> Response:
        return Response((WEB / "llms.txt").read_text(encoding="utf-8"),
                        media_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "max-age=3600"})

    @app.post("/api/agent/onboard")
    async def agent_onboard(request: Request) -> JSONResponse:
        if not enabled():
            return _off()
        ipb = ctx.bucket(ctx.client_ip(request))
        if not auth.allow_rate("agent-onboard-ip:" + ipb, LIMITS["onboard_ip_hour"], 3600):
            return _json({"error": "too many onboarding requests, try later"}, 429,
                         {"Retry-After": "3600"})
        body = await _body(request)
        if body is None:
            return _json({"error": "expected a small JSON object {agent_name, email}"}, 400)
        try:
            name = aa.canonical_agent_name(body.get("agent_name"))
            email = aa.canonical_email(body.get("email"))
        except aa.OnboardingError as exc:
            return _json({"error": str(exc)}, 400)
        if not ctx.smtp_configured():
            # Honest, and independent of the address: nothing can be verified
            # without mail, so do not pretend a code was sent.
            return _json({"error": "onboarding email is not available on this server"}, 503)
        eh = auth._hash(email)
        if not (auth.allow_rate("agent-onboard-email-h:" + eh, LIMITS["onboard_email_hour"], 3600)
                and auth.allow_rate("agent-onboard-email-d:" + eh, LIMITS["onboard_email_day"], 86400)):
            # Same answer as success: the per-address limit must not reveal
            # that someone else has been asking for this address.
            return _json({"ok": True, "message": ONBOARD_MESSAGE}, 202)
        if not (auth.allow_rate("agent-onboard-global-h", LIMITS["onboard_global_hour"], 3600)
                and auth.allow_rate("agent-onboard-global-d", LIMITS["onboard_global_day"], 86400)):
            return _json({"error": "onboarding is busy, try again later"}, 429,
                         {"Retry-After": "3600"})
        aa.purge()
        email, name, code, challenge = aa.start(name, email)
        subject, text = aa.verification_email(name, code)
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, ctx.send_email, email, subject, text)
        except Exception as exc:  # noqa: BLE001
            # Never log the address or the code. Drop THIS code (it was never
            # delivered) and only this one: a newer code for the same address
            # may have been issued and delivered in the meantime.
            aa.cancel_pending(email, challenge)
            LOG.warning("agent verification email failed: %s",
                        auth.delivery_failure_class(exc))
        return _json({"ok": True, "message": ONBOARD_MESSAGE}, 202)

    @app.post("/api/agent/verify")
    async def agent_verify(request: Request) -> JSONResponse:
        if not enabled():
            return _off()
        if not auth.allow_rate("agent-verify-ip:" + ctx.bucket(ctx.client_ip(request)),
                               LIMITS["verify_ip_hour"], 3600):
            return _json({"error": "too many verification attempts, try later"}, 429,
                         {"Retry-After": "3600"})
        body = await _body(request) or {}
        res = aa.verify(body.get("email"), body.get("code"))
        if not res.ok:
            if res.reason == "agent_limit":
                return _json({"error": "this address already has the maximum of %d agents"
                                       % aa.MAX_AGENTS_PER_EMAIL, "reason": "agent_limit"}, 409)
            return _json({"error": "invalid or expired code", "reason": "invalid_or_expired"}, 400)
        return _json({"ok": True, "api_key": res.key, **res.info,
                      "shown_once": True,
                      "usage": "Send it as 'Authorization: Bearer <api_key>'. It is shown "
                               "only now; Hoki stores a hash and cannot show it again.",
                      "docs": DOCS_URL}, 201)

    # ----- authenticated, read-only
    def _guarded(endpoint: str):
        def deco(fn):
            async def wrapper(request: Request):
                if not enabled():
                    return _off()
                row, err = _authenticate(ctx, request, endpoint)
                if err is not None:
                    return err
                code, body = await fn(request, row)
                return _json(body, code)
            wrapper.__name__ = "agent_" + endpoint.replace("/", "_").replace("-", "_")
            return wrapper
        return deco

    async def _whoami(request, row):
        return 200, {"agent_name": row["agent_name"], "key_id": row["key_id"],
                     "key_prefix": row["key_prefix"], "scopes": row["scopes"].split(),
                     "created_at": row["created_at"],
                     "limits": {"per_hour": LIMITS["key_hour"], "per_day": LIMITS["key_day"]},
                     "usage": aa.usage(row["key_id"])}

    async def _status(request, row):
        return status(ctx)

    async def _vehicles(request, row):
        q = request.query_params
        return vehicles(ctx, q.get("mode", "all"), q.get("route"))

    async def _stations(request, row):
        return stations(ctx)

    async def _departures(request, row):
        q = request.query_params
        return await departures(ctx, q.get("station"), q.get("limit", 8))

    async def _terminals(request, row):
        return ferry_terminals(ctx)

    async def _ferry_deps(request, row):
        q = request.query_params
        return await ferry_departures(ctx, q.get("terminal"), q.get("limit", 8))

    async def _alerts(request, row):
        return await alerts(ctx)

    for path, ep, fn in (("/api/agent/v1/whoami", "whoami", _whoami),
                         ("/api/agent/v1/status", "status", _status),
                         ("/api/agent/v1/vehicles", "vehicles", _vehicles),
                         ("/api/agent/v1/stations", "stations", _stations),
                         ("/api/agent/v1/departures", "departures", _departures),
                         ("/api/agent/v1/ferry/terminals", "ferry-terminals", _terminals),
                         ("/api/agent/v1/ferry/departures", "ferry-departures", _ferry_deps),
                         ("/api/agent/v1/alerts", "alerts", _alerts)):
        app.add_api_route(path, _guarded(ep)(fn), methods=["GET"])

    @app.post("/api/agent/v1/key/rotate")
    async def agent_rotate(request: Request) -> JSONResponse:
        if not enabled():
            return _off()
        row, err = _authenticate(ctx, request, "key-rotate")
        if err is not None:
            return err
        if not auth.allow_rate("agent-rotate-acct:" + str(row["account_id"]),
                               LIMITS["rotate_key_day"], 86400):
            return _json({"error": "too many rotations, try later"}, 429)
        out = aa.rotate(row["key_id"])
        if out is None:
            return _unauthorised()
        raw, info = out
        return _json({"ok": True, "api_key": raw, **info, "shown_once": True,
                      "previous_key": "revoked"}, 201)

    @app.post("/api/agent/v1/key/revoke")
    async def agent_revoke(request: Request) -> JSONResponse:
        if not enabled():
            return _off()
        row, err = _authenticate(ctx, request, "key-revoke")
        if err is not None:
            return err
        aa.revoke(row["key_id"], "self")
        return _json({"ok": True, "revoked": True, "key_prefix": row["key_prefix"]})

    @app.post("/api/agent/mcp")
    async def agent_mcp(request: Request):
        if not enabled():
            return _off()
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in (SITE, "https://www.hoki.co.nz"):
            # DNS-rebinding guard from the MCP transport spec.
            return _json({"error": "origin not allowed"}, 403)
        # Authenticate AND charge the rate limits before reading or parsing
        # the body: an unauthenticated or throttled caller costs one key
        # lookup, never a body read or a JSON parse. Usage is recorded once
        # the tool name is known.
        row, err = _authenticate(ctx, request, None)
        if err is not None:
            return err
        problem = transport_problem(request)
        if problem is not None:
            _record(row, "mcp:rejected")
            return _rpc_error(None, -32600, problem[1], problem[0])
        try:
            raw = await read_capped(request)
        except BodyTooLarge:
            _record(row, "mcp:rejected")
            return _rpc_error(None, -32600, "request too large", 413)
        try:
            msg = json.loads(raw or b"null")
        except (ValueError, RecursionError):
            _record(row, "mcp:rejected")
            return _rpc_error(None, -32700, "parse error", 400)
        if has_invalid_unicode(msg):
            # Never echo (the id) or record anything from such a body.
            _record(row, "mcp:rejected")
            return _rpc_error(None, -32700, "parse error: strings must be valid Unicode", 400)
        endpoint = "mcp"
        if isinstance(msg, dict) and isinstance(msg.get("method"), str):
            m = msg["method"]
            endpoint = ("mcp:" + m if m in ("initialize", "ping", "tools/list", "tools/call")
                        else "mcp:notification" if m.startswith("notifications/") else "mcp:other")
            params = msg.get("params")
            if m == "tools/call" and isinstance(params, dict) \
                    and isinstance(params.get("name"), str) and params["name"] in _TOOL_NAMES:
                endpoint = "mcp:" + params["name"]
        _record(row, endpoint)
        return await handle_mcp(ctx, msg)

    @app.post(PUBLIC_MCP_PATH)
    async def agent_public_mcp(request: Request):
        """Keyless, read-only MCP for AI apps that cannot hold an API key
        (ChatGPT apps and Claude connectors offer OAuth or no auth only).

        Same tools and payloads as the keyed endpoint. Throttled before the
        body is read. Stores nothing per caller beyond the salted-hash rate
        bucket, which expires with its hour.
        """
        if not public_enabled():
            return _json({"error": "the public MCP endpoint is switched off",
                          "docs": DOCS_URL}, 503)
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") not in (SITE, "https://www.hoki.co.nz"):
            return _json({"error": "origin not allowed"}, 403)
        ipb = ctx.bucket(ctx.client_ip(request))
        if not auth.allow_rate("agent-pub-ip:" + ipb, LIMITS["public_ip_hour"], 3600):
            return _json({"error": "too many requests from this address, try later"}, 429,
                         {"Retry-After": "600"})
        if not auth.allow_rate("agent-pub-global", LIMITS["public_global_hour"], 3600):
            return _json({"error": "Hoki is busy, try later"}, 429, {"Retry-After": "300"})
        problem = transport_problem(request)
        if problem is not None:
            return _rpc_error(None, -32600, problem[1], problem[0])
        try:
            raw = await read_capped(request)
        except BodyTooLarge:
            return _rpc_error(None, -32600, "request too large", 413)
        try:
            msg = json.loads(raw or b"null")
        except (ValueError, RecursionError):
            return _rpc_error(None, -32700, "parse error", 400)
        return await handle_mcp(ctx, msg, public=True)

    @app.get(PUBLIC_MCP_PATH)
    async def agent_public_mcp_get() -> Response:
        return Response(status_code=405, headers={"Allow": "POST", **NO_STORE})

    @app.get("/api/agent/mcp")
    async def agent_mcp_get() -> Response:
        # No server-initiated stream: this server only answers requests.
        return Response(status_code=405, headers={"Allow": "POST", **NO_STORE})

    # ----- operator (ADMIN_TOKEN) views: aggregate only
    @app.get("/api/admin/agents")
    async def admin_agents(request: Request) -> JSONResponse:
        if not ctx.admin_ok(request):
            return _json({"error": "not authorised"}, 401)
        return _json({"keys": aa.admin_summary(), "limits": LIMITS})

    @app.post("/api/admin/agents/keys/{key_id}/revoke")
    async def admin_revoke(key_id: int, request: Request) -> JSONResponse:
        if not ctx.admin_ok(request):
            return _json({"error": "not authorised"}, 401)
        ok = aa.revoke(key_id, "admin")
        return _json({"ok": ok, "key_id": key_id}, 200 if ok else 404)
