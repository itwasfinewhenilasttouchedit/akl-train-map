"""Unit tests for the ferry terminal board: parent/pier grouping done by
build_static.build_ferry_geo(), the departure board built from it in
journey.ferry_departures_at(), and the simplified geometry shipped to the
browser. Everything here is synthetic GTFS rows and temporary module state —
no network, no real GTFS zip, no AT key.
"""
from __future__ import annotations

from datetime import datetime

import build_static
import journey
import live


def stop(stop_id, code, name, lat, lon, parent=""):
    return {"stop_id": stop_id, "stop_code": code, "stop_name": name,
            "stop_lat": str(lat), "stop_lon": str(lon), "parent_station": parent}


def _fixture():
    """One route (DEV), one trip that loops: Devonport pier 1 -> Downtown ->
    Devonport pier 2 -> Somewhere Wharf (arrival). Devonport's two piers share
    a parent_station; Downtown and Somewhere Wharf resolve to no parent, so
    each becomes its own single-pier terminal.
    """
    routes = {"101": {"route_id": "101", "route_short_name": "DEV",
                      "route_long_name": "Devonport Ferry"}}
    ferry_trips = [{"trip_id": "T1", "route_id": "101", "direction_id": "0",
                    "shape_id": "SH1", "service_id": "S1"}]
    stops_all = {
        "P1": stop("P1", "9670", "Devonport Pier 1", -36.8302, 174.7937, parent="TERM1"),
        "P2": stop("P2", "9672", "Devonport Pier 2", -36.8303, 174.7938, parent="TERM1"),
        "TERM1": stop("TERM1", "96701", "Ferry Terminal - Devonport", -36.8332, 174.7954),
        "P4": stop("P4", "9701", "Ferry Terminal - Downtown", -36.8427, 174.7670),
        "P5": stop("P5", "9702", "Somewhere Wharf", -36.85, 174.80),
    }
    stop_times = [
        {"trip_id": "T1", "stop_id": "P1", "stop_sequence": "1", "departure_time": "07:58:00"},
        {"trip_id": "T1", "stop_id": "P4", "stop_sequence": "2", "departure_time": "08:05:00"},
        {"trip_id": "T1", "stop_id": "P2", "stop_sequence": "3", "departure_time": "08:20:00"},
        {"trip_id": "T1", "stop_id": "P5", "stop_sequence": "4", "departure_time": "08:30:00"},
    ]
    shapes_rows = [
        {"shape_id": "SH1", "shape_pt_sequence": "1", "shape_pt_lat": "-36.8000", "shape_pt_lon": "174.8000"},
        {"shape_id": "SH1", "shape_pt_sequence": "2", "shape_pt_lat": "-36.8001", "shape_pt_lon": "174.8000"},
        {"shape_id": "SH1", "shape_pt_sequence": "3", "shape_pt_lat": "-36.8002", "shape_pt_lon": "174.8000"},
        {"shape_id": "SH1", "shape_pt_sequence": "4", "shape_pt_lat": "-36.8003", "shape_pt_lon": "174.8000"},
        {"shape_id": "SH1", "shape_pt_sequence": "5", "shape_pt_lat": "-36.8004", "shape_pt_lon": "174.8000"},
        {"shape_id": "SH1", "shape_pt_sequence": "6", "shape_pt_lat": "-36.8005", "shape_pt_lon": "174.8000"},
    ]
    return routes, ferry_trips, stop_times, stops_all, shapes_rows


# Every day of 2026: the board only lists trips whose service runs that date.
CALENDAR = [{"service_id": "S1", "monday": "1", "tuesday": "1", "wednesday": "1",
             "thursday": "1", "friday": "1", "saturday": "1", "sunday": "1",
             "start_date": "20260101", "end_date": "20261231"}]


def _geo_with_calendar():
    routes, ferry_trips, stop_times, stops_all, shapes_rows = _fixture()
    return build_static.build_ferry_geo(routes, ferry_trips, stop_times, stops_all,
                                        shapes_rows, calendar=CALENDAR, calendar_dates=[])


def _fg(geo):
    return {"terminals": geo["terminals"], "stops": geo["stops"], "trips": geo["trips"],
            "service_dates": geo["service_dates"], "calendar_window": geo["calendar_window"],
            "service_unknown": geo["service_unknown"]}


def test_parent_terminal_and_pier_grouping():
    routes, ferry_trips, stop_times, stops_all, shapes_rows = _fixture()
    geo = build_static.build_ferry_geo(routes, ferry_trips, stop_times, stops_all, shapes_rows)

    devonport = geo["terminals"]["96701"]
    assert devonport["name"] == "Ferry Terminal - Devonport"
    assert sorted(devonport["piers"]) == ["9670", "9672"]

    # No resolvable parent_station -> each pier becomes its own single-pier terminal.
    assert geo["terminals"]["9701"] == {"name": "Ferry Terminal - Downtown",
                                        "lat": -36.8427, "lon": 174.767, "piers": ["9701"]}
    assert geo["terminals"]["9702"]["piers"] == ["9702"]

    assert geo["parent_code"] == {
        "Ferry Terminal - Devonport": "96701",
        "Ferry Terminal - Downtown": "9701",
        "Somewhere Wharf": "9702",
    }
    # Realtime stop_id -> pier stop_code, for placing ferry trip updates.
    assert geo["stop_ids"] == {"P1": "9670", "P2": "9672", "P4": "9701",
                               "P5": "9702"}, geo["stop_ids"]
    print("parent terminal + pier grouping ok")


def test_ferry_departures_include_pier_and_dont_drop_a_trip_with_a_past_call():
    """A looping trip calls at the SAME terminal twice: once already departed,
    once still upcoming. The upcoming call must still be found -- a trip is
    not a departure board row only once, in its first chronological call.
    """
    geo = _geo_with_calendar()

    old_fg = journey._FG
    journey._FG = _fg(geo)
    try:
        now = datetime(2026, 1, 10, 8, 6, 0)          # 08:06 -> secs_now = 29160
        deps = journey.ferry_departures_at("96701", now)
    finally:
        journey._FG = old_fg

    assert len(deps) == 1, deps
    dep = deps[0]
    assert dep["trip_id"] == "T1"
    assert dep["dep"] == "08:20"
    assert dep["dep_s"] == 30000
    assert dep["mins_away"] == 14
    assert dep["stop_code"] == "9672"
    assert dep["pier"] == "Devonport Pier 2"
    assert dep["route"] == "DEV"
    assert dep["dest"] == "Somewhere Wharf"
    print("ferry departures keep a later call after an earlier past one, with pier ok")


def test_ferry_departures_match_live_vessel_fields():
    """The timetable board (journey.ferry_departures_at) and the live vessel
    layer (live.ferry_positions) are built from the GTFS feed by two separate
    code paths that must never drift apart on how they name a route or a
    destination for the same trip.
    """
    geo = _geo_with_calendar()

    old_fg = journey._FG
    old_routes, old_trips, old_ids = live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS
    journey._FG = _fg(geo)
    try:
        now = datetime(2026, 1, 10, 8, 6, 0)
        dep = journey.ferry_departures_at("96701", now)[0]

        # Same route_id/trip_id, built the same way build_static.main() builds
        # FERRY_ROUTES/FERRY_TRIPS for live.py -- route_short_name, and the
        # final scheduled stop's name as dest.
        live.FERRY_ROUTE_IDS = {"101"}
        live.FERRY_ROUTES = {"101": {"name": "DEV", "colour": "#2a8cc8"}}
        live.FERRY_TRIPS = {"T1": {"route": "DEV", "dest": "Somewhere Wharf"}}

        entity = {"vehicle": {"vehicle": {"id": "boat-1", "label": "Kea"},
                              "trip": {"route_id": "101", "trip_id": "T1"},
                              "position": {"latitude": -36.84, "longitude": 174.78,
                                          "bearing": 120},
                              "timestamp": 1_800_000_000}}
        rows = live.ferry_positions([entity], now=1_800_000_010)

        assert len(rows) == 1, rows
        vessel = rows[0]
        assert vessel["route"] == dep["route"] == "DEV"
        assert vessel["dest"] == dep["dest"] == "Somewhere Wharf"
    finally:
        journey._FG = old_fg
        live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS = old_routes, old_trips, old_ids
    print("ferry departures and live vessel fields agree on route/dest ok")


def test_simplified_ferry_geometry_output_shape():
    """Mirrors the web-shapes block in build_static.main(): pick the
    representative shape per route+direction, then thin it with simplify()
    for the browser copy. Six points 25m apart, two of which the 25m
    threshold does not clear, must come back as three.
    """
    routes, ferry_trips, stop_times, stops_all, shapes_rows = _fixture()
    geo = build_static.build_ferry_geo(routes, ferry_trips, stop_times, stops_all, shapes_rows)

    assert geo["routes"] == {"DEV": {"name": "DEV", "colour": build_static.FERRY_COLOUR}}
    assert geo["rep_shape"] == {"DEV|0": "SH1"}

    ferry_web_shapes = {}
    for key, sh in geo["rep_shape"].items():
        ferry_web_shapes[key] = {"route": key.split("|")[0],
                                 "path": build_static.simplify(geo["shapes"][sh])}

    assert ferry_web_shapes == {
        "DEV|0": {"route": "DEV",
                  "path": [[-36.8, 174.8], [-36.8003, 174.8], [-36.8005, 174.8]]},
    }
    print("simplified ferry geometry output shape ok")


if __name__ == "__main__":
    test_parent_terminal_and_pier_grouping()
    test_ferry_departures_include_pier_and_dont_drop_a_trip_with_a_past_call()
    test_ferry_departures_match_live_vessel_fields()
    test_simplified_ferry_geometry_output_shape()
    print("all ferry terminal tests passed")
