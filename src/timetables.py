"""Runtime access to the build-time timetables (output/timetables.json).

The server never parses GTFS. build_static.py (via timetable_build.py) bakes a
~40 KB file at image build time; this module loads it lazily, decodes a
grid on demand, and answers the date questions the pages ask (is it stale,
which upcoming dates break the usual pattern). See timetable_build.py for the
file format and for how day groups are derived.
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_CACHE: dict = {}
DAY_LONG = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
            "Saturday", "Sunday")


def path() -> Path:
    return Path(os.environ.get("TIMETABLES_JSON") or ROOT / "output" / "timetables.json")


def data() -> dict:
    """The baked timetables, or {} if this build has none (pages degrade)."""
    p = path()
    key = str(p)
    if _CACHE.get("key") != key:
        try:
            d = json.loads(p.read_text())
            if not isinstance(d, dict):
                d = {}
        except (OSError, ValueError):
            d = {}
        _CACHE.clear()
        _CACHE.update(key=key, data=d)
    return _CACHE["data"]


def reset() -> None:
    _CACHE.clear()


def rail(code: str) -> dict | None:
    return (data().get("rail") or {}).get(code)


def ferry_routes() -> list[tuple[str, dict]]:
    """[(code, entry)] sorted by display name."""
    f = data().get("ferry") or {}
    return sorted(f.items(), key=lambda kv: (kv[1].get("name") or kv[0]).lower())


def ferry_by_slug(slug: str) -> tuple[str, dict] | None:
    want = (slug or "").strip().lower()
    for code, e in (data().get("ferry") or {}).items():
        if e.get("slug") == want:
            return code, e
    return None


def ferry_by_code(code: str) -> tuple[str, dict] | None:
    want = (code or "").strip().upper()
    e = (data().get("ferry") or {}).get(want)
    return (want, e) if e else None


def dir_by_slug(entry: dict, slug: str) -> dict | None:
    return next((d for d in entry.get("dirs") or [] if d.get("slug") == slug), None)


def group_index(entry: dict, slug: str) -> int | None:
    for i, g in enumerate(entry.get("groups") or []):
        if g.get("slug") == slug:
            return i
    return None


def rows(d: dict, gi: int) -> list[list[int | None]]:
    """Decoded rows (minutes after midnight per slot) running on group gi."""
    out = []
    profiles = d.get("profiles") or []
    for start, p, mask in d.get("trips") or []:
        if not (mask >> gi) & 1:
            continue
        out.append([None if o is None else start + o for o in profiles[p]])
    return out


def fmt(minutes: int) -> str:
    """Minutes after service-day midnight -> HH:MM (24:30 -> 00:30)."""
    return f"{(minutes // 60) % 24:02d}:{minutes % 60:02d}"


def parse(iso: str) -> date | None:
    try:
        return date.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


def nice_date(iso: str, year: bool = True) -> str:
    d = parse(iso)
    if not d:
        return iso or ""
    s = f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"
    return s + (f" {d.year}" if year else "")


def is_stale(today: date) -> bool:
    """True once today is past the schedule the file was built from.

    Timetables only refresh when the image is rebuilt (i.e. on a deploy), so
    a long gap between deploys can outlive AT's published schedule. Past the
    end date the pages stop showing times rather than show wrong ones.
    """
    end = parse(data().get("feed_end") or "")
    win = (data().get("window") or [None, None])[-1]
    w_end = parse(win or "")
    last = max([x for x in (end, w_end) if x], default=None)
    return last is None or today > last


def upcoming_exceptions(entry: dict, today: date, days: list[int] | None = None,
                        horizon_days: int = 56) -> list[tuple[str, str]]:
    """[(iso_date, same_as)] from today on, optionally only these weekdays."""
    out = []
    for iso, same in entry.get("exceptions") or []:
        d = parse(iso)
        if not d or d < today or (d - today).days > horizon_days:
            continue
        if days is not None and d.weekday() not in days:
            continue
        out.append((iso, same))
    return out


def also_used_on(entry: dict, slug: str, today: date, horizon_days: int = 56) -> list[str]:
    """Dates OUTSIDE a group's own days that run this group's timetable
    (e.g. Christmas Day running the Sunday timetable)."""
    return [iso for iso, same in upcoming_exceptions(entry, today, None, horizon_days)
            if same == slug]
