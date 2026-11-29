"""Eventfinda parsing and fetch support for the server-side archive poller.

Only exact Eventfinda venue mappings are retained. This module does not infer
crowding and does not expose event data to clients.
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

EVENTFINDA_URL = "https://api.eventfinda.co.nz/v2/events.json"
EVENT_WINDOW_S = 7 * 24 * 3600
EVENTFINDA_USERNAME = "wwwhokiconz"
EVENTFINDA_LOCATION_SLUGS = "auckland-eden-park,spark-arena-auckland"
EVENTFINDA_STATIONS = {"Eden Park": "Kingsland", "Spark Arena": "Waitemata"}


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def parse_time(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    raw = _text(value)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _url(value: Any) -> str | None:
    value = _text(value)
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        return None
    if parsed.hostname not in {"eventfinda.co.nz", "www.eventfinda.co.nz"}:
        return None
    return value


def _in_window(start: float, end: float | None, now: float) -> bool:
    return start <= now + EVENT_WINDOW_S and (end is None or end >= now)


def _venue_name(value: Any) -> str:
    if isinstance(value, dict):
        nested = value.get("venue")
        if isinstance(value.get("name"), str):
            return _text(value["name"])
        if isinstance(nested, dict):
            return _text(nested.get("name"))
        return ""
    return _text(value)


def _eventfinda_items(payload: Any) -> list[dict]:
    if not isinstance(payload, dict):
        raise ValueError("Eventfinda response is not an object")
    items = payload.get("events", payload.get("results"))
    if not isinstance(items, list):
        raise ValueError("Eventfinda events list is missing")
    return items


def parse_eventfinda(payload: Any, now: float | None = None) -> list[dict]:
    """Return relevant records from exact managed Eventfinda venues only."""
    now = time.time() if now is None else now
    rows = []
    for item in _eventfinda_items(payload):
        if not isinstance(item, dict):
            raise ValueError("malformed Eventfinda event")
        venue = _venue_name(item.get("venue") or item.get("location"))
        station = EVENTFINDA_STATIONS.get(venue)
        if station is None:
            continue
        source_url = _url(item.get("url") or item.get("event_url"))
        start = parse_time(item.get("datetime_start") or item.get("start"))
        end = parse_time(item.get("datetime_end") or item.get("end"))
        title = _text(item.get("name") or item.get("title"))
        if not title or not source_url or start is None:
            continue
        if end is not None and end < start:
            continue
        if not _in_window(start, end, now):
            continue
        rows.append({"title": title, "start": start, "end": end,
                     "venue": venue, "station": station,
                     "source_url": source_url})
    return rows


async def fetch_eventfinda(username: str, password: str,
                           now: float | None = None) -> list[dict]:
    """Fetch the managed venues for the same seven-day UTC window we parse.

    Eventfinda's events endpoint documents ``location_slug``, ``start_date``,
    and ``end_date`` query parameters; comma-separated location slugs are used
    here to constrain the daily pull to the two managed venues.
    """
    window_start = datetime.fromtimestamp(
        time.time() if now is None else now, tz=timezone.utc).date()
    params = {
        "location_slug": EVENTFINDA_LOCATION_SLUGS,
        "start_date": window_start.isoformat(),
        "end_date": (window_start + timedelta(days=7)).isoformat(),
        "order": "date",
    }
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        response = await client.get(
            EVENTFINDA_URL, params=params,
            auth=httpx.BasicAuth(username, password))
        response.raise_for_status()
        return parse_eventfinda(response.json(), now=now)
