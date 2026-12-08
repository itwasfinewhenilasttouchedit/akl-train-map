"""Ferry filtering stays route-based and never leaks buses into the map payload,
and every ferry-card field is either backed by AT / the timetable or absent."""
from __future__ import annotations

import live


def entity(route, trip, label="Te Maki", vehicle_id="boat-7", lat: float | None=-36.84,
           lon=174.77, timestamp=1_800_000_000, bearing=91, speed=None, occ=None):
    pos = {"latitude": lat, "longitude": lon, "bearing": bearing}
    if speed is not None:
        pos["speed"] = speed
    v = {"vehicle": {"id": vehicle_id, "label": label},
         "trip": {"route_id": route, "trip_id": trip},
         "position": pos, "timestamp": timestamp}
    if occ is not None:
        v["occupancy_status"] = occ
    return {"vehicle": v}


def tu(route, trip, stop_id=None, t=None, delay=None, rel=0, kind="arrival", seq=2):
    """A ferry trip_update in AT's legacy JSON shape (single stop object)."""
    upd = {"trip": {"trip_id": trip, "route_id": route, "schedule_relationship": rel},
           "timestamp": 1_799_990_000, "delay": delay if delay is not None else 0}
    if stop_id is not None:
        ev = {"time": t}
        if delay is not None:
            ev["delay"] = delay
        upd["stop_time_update"] = {"stop_sequence": seq, kind: ev,
                                   "stop_id": stop_id, "schedule_relationship": 0}
    return {"trip_update": upd}


NOW = 1_800_000_010                       # 21:00:10 NZDT
SECS = live.service_seconds(NOW)

# Downtown (2 piers) -> Devonport (1 pier). Departed 10 min ago, due in 15.
GEO = {
    "terminals": {
        "96001": {"name": "Ferry Terminal - Downtown", "lat": -36.8427, "lon": 174.767,
                  "piers": ["9702", "9703"]},
        "96701": {"name": "Ferry Terminal - Devonport", "lat": -36.8332, "lon": 174.7954,
                  "piers": ["9670"]},
    },
    "stops": {
        "9702": {"name": "Downtown Ferry Terminal Pier 2", "lat": -36.8427, "lon": 174.767},
        "9703": {"name": "Downtown Ferry Terminal Pier 3", "lat": -36.8420, "lon": 174.767},
        "9670": {"name": "Devonport Ferry Terminal", "lat": -36.8332, "lon": 174.7954},
    },
    "trips": {
        "F-1": {"route": "DEV", "calls": [["9703", SECS - 600], ["9670", SECS + 900]]},
        "F-B": {"route": "DEV", "calls": [["9670", SECS - 600], ["9702", SECS + 900]]},
    },
    "stop_ids": {"9703-aa": "9703", "9670-bb": "9670", "9702-cc": "9702"},
}


class patched:
    """Swap the module's baked ferry tables for the duration of a test."""

    def __enter__(self):
        self.old = (live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS, live.FERRY_GEO)
        live.FERRY_ROUTES = {"DEV-209": {"name": "DEV", "colour": "#2a8cc8"}}
        live.FERRY_TRIPS = {"F-1": {"route": "DEV", "dest": "Devonport Ferry Terminal"},
                            "F-B": {"route": "DEV", "dest": "Downtown Ferry Terminal Pier 2"}}
        live.FERRY_ROUTE_IDS = set(live.FERRY_ROUTES)
        live.FERRY_GEO = GEO
        return self

    def __exit__(self, *exc):
        (live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS, live.FERRY_GEO) = self.old


def test_ferry_filter_and_payload():
    old_routes, old_trips, old_ids = live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS
    try:
        live.FERRY_ROUTES = {"DEV-209": {"name": "DEV", "colour": "#2a8cc8"}}
        live.FERRY_TRIPS = {"F-1": {"route": "DEV", "dest": "Downtown"}}
        live.FERRY_ROUTE_IDS = set(live.FERRY_ROUTES)
        rows = live.ferry_positions([
            entity("DEV-209", "F-1"),
            entity("22-201", "BUS-1", label="Bus 12"),
            entity("DEV-209", "F-2", timestamp=1_799_999_000),
            entity("DEV-209", "F-3", lat=None),
        ], now=1_800_000_010)
        # Sparse vessel (no speed, no occupancy, trip not in the timetable):
        # exactly the original minimal shape -- no new key appears empty.
        assert rows == [{"id": "ferry:boat-7:F-1", "vessel": "Te Maki",
                         "route": "DEV", "dest": "Downtown", "colour": "#2a8cc8",
                         "lat": -36.84, "lon": 174.77, "bearing": 91.0,
                         "fix_age_s": 10, "trip_id": "F-1"}], rows
    finally:
        live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS = old_routes, old_trips, old_ids
    print("ferry filtering and minimal payload ok")


def test_speed_and_occupancy_only_when_published():
    with patched():
        full, = live.ferry_positions([entity("DEV-209", "F-1", speed=6.3276612, occ=1)], NOW)
        assert full["speed_kmh"] == 22.8, full
        assert full["occupancy"] == 1, full
        bare, = live.ferry_positions([entity("DEV-209", "F-1")], NOW)
        assert "speed_kmh" not in bare and "occupancy" not in bare, bare
        # AT's "0" speed is a real reading (berthed), not missing data.
        zero, = live.ferry_positions([entity("DEV-209", "F-1", speed=0)], NOW)
        assert zero["speed_kmh"] == 0.0, zero
        # A bool or string occupancy is not an AT enum value.
        odd, = live.ferry_positions([entity("DEV-209", "F-1", occ=True)], NOW)
        assert "occupancy" not in odd, odd
    print("speed / occupancy present only when AT sends them ok")


def test_timetable_only_card_fields():
    """No trip update (the common case, measured 0 of 6 live vessels): origin,
    terminus, next stop and a TIMETABLE eta -- no delay, no 'left X'."""
    with patched():
        # Mid-harbour between Downtown and Devonport.
        f, = live.ferry_positions([entity("DEV-209", "F-1", lat=-36.838, lon=174.78)], NOW)
        assert f["origin"] == "Ferry Terminal - Downtown", f
        assert f["terminus"] == "Ferry Terminal - Devonport", f
        assert f["next_stop"] == "Ferry Terminal - Devonport", f
        assert f["eta_s"] == 900, f
        assert f["eta_live"] is False, f
        assert "delay_s" not in f and "from" not in f, f
        assert "pier" not in f, f                       # Devonport: single pier
    print("timetable-only fields ok")


def test_observed_update_gives_delay_from_and_live_eta():
    with patched():
        upd = live.index_ferry_updates(
            [tu("DEV-209", "F-1", "9703-aa", t=NOW - 400, delay=120, kind="departure", seq=1)], NOW)
        assert upd == {"F-1": {"code": "9703", "t": NOW - 400, "delay": 120,
                               "observed": True}}, upd
        f, = live.ferry_positions([entity("DEV-209", "F-1", lat=-36.838, lon=174.78)], NOW, upd)
        assert f["delay_s"] == 120 and f["eta_live"] is True, f
        assert f["from"] == "Ferry Terminal - Downtown", f
        assert f["next_stop"] == "Ferry Terminal - Devonport", f
        assert f["eta_s"] == 900 + 120, f
    print("observed update -> delay, from, live eta ok")


def test_pier_number_when_the_terminal_has_several():
    with patched():
        f, = live.ferry_positions([entity("DEV-209", "F-B", lat=-36.838, lon=174.78)], NOW)
        assert f["next_stop"] == "Ferry Terminal - Downtown" and f["pier"] == "2", f
    print("pier number ok")


def test_arrived_at_terminus_has_no_next_stop():
    with patched():
        upd = live.index_ferry_updates(
            [tu("DEV-209", "F-1", "9670-bb", t=NOW - 60, delay=-30)], NOW)
        f, = live.ferry_positions([entity("DEV-209", "F-1", lat=-36.8332, lon=174.7954)], NOW, upd)
        assert f["from"] == "Ferry Terminal - Devonport" and f["delay_s"] == -30, f
        for k in ("next_stop", "eta_s", "eta_live", "pier"):
            assert k not in f, (k, f)
    print("terminus: no next stop ok")


def test_forecast_and_placeholder_updates():
    with patched():
        rows = [
            # future, delay 0: the timetable echoed back -> says nothing
            tu("DEV-209", "F-1", "9703-aa", t=NOW + 3600, delay=0, kind="departure", seq=1),
            # cancelled: no delay claim
            tu("DEV-209", "F-B", rel=3),
            # bus trip update must never enter the ferry index
            tu("22-201", "BUS-1", "1234-zz", t=NOW - 5, delay=60),
        ]
        assert live.index_ferry_updates(rows, NOW) == {}, live.index_ferry_updates(rows, NOW)
        # A non-zero FUTURE delay is a real forecast for that call.
        upd = live.index_ferry_updates(
            [tu("DEV-209", "F-1", "9670-bb", t=NOW + 1200, delay=300)], NOW)
        assert upd["F-1"]["observed"] is False, upd
        f, = live.ferry_positions([entity("DEV-209", "F-1", lat=-36.838, lon=174.78)], NOW, upd)
        assert f["eta_s"] == 1200 and f["eta_live"] is True and f["delay_s"] == 300, f
        assert "from" not in f, f
        # Unmapped stop_id (older ferry_geo without stop_ids): delay still
        # corrects the timetable, but no stop is claimed.
        upd = live.index_ferry_updates(
            [tu("DEV-209", "F-1", "9999-xx", t=NOW - 100, delay=60)], NOW)
        assert upd["F-1"]["code"] is None, upd
        f, = live.ferry_positions([entity("DEV-209", "F-1", lat=-36.838, lon=174.78)], NOW, upd)
        assert f["eta_s"] == 900 + 60 and f["eta_live"] is True, f
        assert "from" not in f, f
    print("forecast / placeholder / cancelled / unmapped ok")


def test_trip_missing_from_timetable_has_no_route_fields():
    with patched():
        f, = live.ferry_positions([entity("DEV-209", "UNKNOWN", speed=3)], NOW)
        for k in ("origin", "terminus", "next_stop", "eta_s", "eta_live", "from",
                  "delay_s", "pier"):
            assert k not in f, (k, f)
        assert f["speed_kmh"] == 10.8, f
    print("unknown trip: route fields absent ok")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("all ferry tests passed")
