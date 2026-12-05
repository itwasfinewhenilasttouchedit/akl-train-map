"""Ferry filtering stays route-based and never leaks buses into the map payload."""
from __future__ import annotations

import live


def entity(route, trip, label="Te Maki", vehicle_id="boat-7", lat: float | None=-36.84,
           lon=174.77, timestamp=1_800_000_000, bearing=91):
    return {"vehicle": {"vehicle": {"id": vehicle_id, "label": label},
                        "trip": {"route_id": route, "trip_id": trip},
                        "position": {"latitude": lat, "longitude": lon,
                                     "bearing": bearing},
                        "timestamp": timestamp}}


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
        assert rows == [{"id": "ferry:boat-7:F-1", "vessel": "Te Maki",
                         "route": "DEV", "dest": "Downtown", "colour": "#2a8cc8",
                         "lat": -36.84, "lon": 174.77, "bearing": 91.0,
                         "fix_age_s": 10, "trip_id": "F-1"}], rows
    finally:
        live.FERRY_ROUTES, live.FERRY_TRIPS, live.FERRY_ROUTE_IDS = old_routes, old_trips, old_ids
    print("ferry filtering and minimal payload ok")


if __name__ == "__main__":
    test_ferry_filter_and_payload()
    print("all ferry tests passed")
