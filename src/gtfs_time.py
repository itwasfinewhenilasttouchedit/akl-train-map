"""The one place for Auckland time and GTFS service dates.

Three rules:
  * every local time is IANA Pacific/Auckland, never a fixed offset;
  * GTFS stop times count from local noon minus 12 ELAPSED hours on the service
    date (`service_day_origin`), which is not midnight on DST change days;
  * a civil day starts at civil midnight (`service_day_start`).

A realtime trip_id repeats every service day, so a service date has to be
established from evidence. `resolve_service_date` returns None whenever the
evidence does not settle it; callers must then show no live ETA.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

AKL = ZoneInfo("Pacific/Auckland")


def now() -> datetime:
    return datetime.now(AKL)


def local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, AKL)


def service_day_origin(day: date) -> datetime:
    """The instant (aware, UTC) that GTFS times on service date `day` count from."""
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=AKL)
    # Subtract in UTC: aware-datetime arithmetic in one zone is wall-clock
    # arithmetic, which is an hour out across a daylight-saving change.
    return noon.astimezone(timezone.utc) - timedelta(hours=12)


def service_day_start(day: date) -> datetime:
    """Civil midnight at the start of `day`, Auckland."""
    return datetime(day.year, day.month, day.day, tzinfo=AKL)


def instant(day: date, secs: float) -> float:
    """Epoch seconds of GTFS time `secs` (may exceed 24 h) on service date `day`."""
    return service_day_origin(day).timestamp() + secs


def gtfs_date(value) -> date | None:
    """A GTFS YYYYMMDD string, or None if it is not exactly one."""
    s = str(value or "")
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:]))
    except ValueError:
        return None


# -- SQL ----------------------------------------------------------------------
# SQLite has no zone database, so the offset is spelled out as a CASE over the
# zone's transitions. The range is finite: a persisted view built from it must
# be rebuilt if the zone rules change or the data reaches SQL_LAST_YEAR.
SQL_FIRST_YEAR, SQL_LAST_YEAR = 2025, 2045


def _offset(ts: float) -> int:
    return int(local(ts).utcoffset().total_seconds())


@lru_cache(maxsize=1)
def _transitions() -> tuple[tuple[int, int], ...]:
    """((transition epoch, offset in force BEFORE it), ...), then the final one."""
    start = int(datetime(SQL_FIRST_YEAR, 1, 1, tzinfo=timezone.utc).timestamp())
    end = int(datetime(SQL_LAST_YEAR + 1, 1, 1, tzinfo=timezone.utc).timestamp())
    out: list[tuple[int, int]] = []
    prev, step = start, 86400
    for t in range(start + step, end + step, step):
        before = _offset(prev)
        if _offset(t) != before:
            lo, hi = prev, t
            while hi - lo > 1:
                mid = (lo + hi) // 2
                lo, hi = (mid, hi) if _offset(mid) == before else (lo, mid)
            out.append((hi, before))
        prev = t
    out.append((end, _offset(end)))
    return tuple(out)


def _sql_offset(col: str) -> str:
    rows = _transitions()
    whens = " ".join(f"WHEN {col}<{t} THEN {off}" for t, off in rows[:-1])
    return f"(CASE {whens} ELSE {rows[-1][1]} END)"


def sql_day(col: str) -> str:
    """SQL expression: Auckland calendar date of the epoch in `col`."""
    return f"date({col}+{_sql_offset(col)},'unixepoch')"


def sql_hour(col: str) -> str:
    """SQL expression: Auckland hour of day (0-23) of the epoch in `col`."""
    return f"CAST(strftime('%H',{col}+{_sql_offset(col)},'unixepoch') AS INTEGER)"


# -- service dates ------------------------------------------------------------

def runs_on(calendar: dict | None, trip: dict, day: date) -> bool | None:
    """Does `trip` run on `day`? None = the calendar cannot say.

    `calendar` is a baked geometry payload (service_dates, calendar_window,
    service_unknown, calendar_problems). A payload with no calendar at all
    (an older build) or a trip with no `service` key filters nothing.
    """
    calendar = calendar or {}
    if "service" not in trip:
        return True
    if calendar.get("calendar_problems"):
        return None
    dates, window = calendar.get("service_dates"), calendar.get("calendar_window")
    if dates is None or not window:
        return True
    service, iso = trip["service"], day.isoformat()
    if service in (calendar.get("service_unknown") or []) or service not in dates \
            or not window[0] <= iso <= window[1]:
        return None
    return iso in dates[service]


# How far from its scheduled span a trip may be and still be that instance.
# Without a descriptor or a stop event the span is all there is, so it is tight;
# a descriptor names the date outright and only has to be plausible.
SPAN_EARLY_S, SPAN_LATE_S = 30 * 60, 60 * 60
NAMED_EARLY_S, NAMED_LATE_S = 2 * 3600, 6 * 3600
# A stop event is AT's last departure: recent, or a leftover from another run.
EVENT_MAX_AGE_S, EVENT_MAX_AHEAD_S = 3 * 3600, 3600
# |event time - delay - schedule| allowed when AT gives a delay, and the looser
# (early, late) bounds on event time - schedule when it does not.
EVENT_TOLERANCE_S = 600
NO_DELAY_EARLY_S, NO_DELAY_LATE_S = 900, 3 * 3600

# TripDescriptor.schedule_relationship values with no usable static timetable.
UNSCHEDULED = {"1", "2", "5", "ADDED", "UNSCHEDULED", "REPLACEMENT"}


def resolve_service_date(calls: list, now_ts: float, *, trip: dict | None = None,
                         calendar: dict | None = None, start_dates=(),
                         event: dict | None = None,
                         relationship=None) -> date | None:
    """The single service date the evidence supports, else None.

    calls        [[stop_code, gtfs_seconds], ...] of the trip
    start_dates  every realtime `start_date` seen for it (blank ones ignored)
    event        {"code", "t", "delay"} of the trip update's stop event
    """
    if not calls or str(relationship) in UNSCHEDULED:
        return None
    first, last = min(c[1] for c in calls), max(c[1] for c in calls)
    today = local(now_ts).date()
    days = [today + timedelta(days=k) for k in range(-(int(last) // 86400 + 1), 2)]

    named = {str(s).strip() for s in start_dates if str(s or "").strip()}
    if named:
        parsed = gtfs_date(next(iter(named))) if len(named) == 1 else None
        days = [d for d in days if d == parsed]

    has_event = bool(event and event.get("code") and event.get("t") is not None)
    if has_event:
        t, delay = event["t"], event.get("delay")
        times = [c[1] for c in calls if c[0] == event["code"]]
        if not times or not now_ts - EVENT_MAX_AGE_S <= t <= now_ts + EVENT_MAX_AHEAD_S:
            return None

        def fits(d: date) -> bool:
            for s in times:
                if delay is not None:
                    if abs(t - delay - instant(d, s)) <= EVENT_TOLERANCE_S:
                        return True
                elif -NO_DELAY_EARLY_S <= t - instant(d, s) <= NO_DELAY_LATE_S:
                    return True
            return False

        days = [d for d in days if fits(d)]
    else:
        early, late = ((NAMED_EARLY_S, NAMED_LATE_S) if named
                       else (SPAN_EARLY_S, SPAN_LATE_S))
        days = [d for d in days
                if instant(d, first) - early <= now_ts <= instant(d, last) + late]

    running = [(d, runs_on(calendar, trip or {}, d)) for d in days]
    if any(r is None for _d, r in running):
        return None
    days = [d for d, r in running if r]
    return days[0] if len(days) == 1 else None
