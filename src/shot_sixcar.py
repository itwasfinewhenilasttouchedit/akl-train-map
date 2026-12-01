#!/usr/bin/env python3
"""Gate: coupled services draw a second car marker only when zoomed in."""
import json
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8755"
OUT = Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)

passed = failed = 0


def check(name, value):
    global passed, failed
    ok = bool(value)
    print(("PASS " if ok else "FAIL ") + name)
    passed += ok
    failed += not ok


FIXTURE = {
    "source": "gtfs-realtime",
    "age_s": 1,
    "in_service": 2,
    "out_of_service": 0,
    "count": 2,
    "trains": [
        {"id": "six-lead", "set_no": 1001, "unit": "AMP 1001",
         "lat": -36.8500, "lon": 174.7600, "bearing": 90,
         "moving": True, "in_service": True, "route": "Western",
         "line": "Western", "colour": "#f15a24", "dest": "Swanson",
         "to": "Kingsland", "eta_s": 120},
        {"id": "three-lead", "set_no": 1002, "unit": "AMP 1002",
         "lat": -36.8550, "lon": 174.7650, "bearing": 180,
         "moving": True, "in_service": True, "route": "Western",
         "line": "Western", "colour": "#f15a24", "dest": "Swanson",
         "to": "Morningside", "eta_s": 180},
    ],
    "services": [
        {"lead_id": "six-lead", "set_nos": [1001, 1003],
         "units": ["AMP 1001", "AMP 1003"], "cars": 6},
        {"lead_id": "three-lead", "set_nos": [1002],
         "units": ["AMP 1002"], "cars": 3},
    ],
}


def main():
    global passed, failed
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def api(route):
            if route.request.url.endswith("/api/trains"):
                route.fulfill(json=FIXTURE)
            else:
                route.continue_()

        page.route("**/api/**", api)
        page.goto(BASE + "/?test=sixcar", wait_until="domcontentloaded")
        page.wait_for_timeout(1200)

        def visible_car2():
            return page.locator(".leaflet-marker-icon.train .car2").evaluate_all(
                "els => els.filter(e => getComputedStyle(e).display !== 'none').length")

        page.evaluate("map.setZoom(11)")
        page.wait_for_timeout(300)
        check("zoom 11 hides both second-car markers", visible_car2() == 0)
        page.screenshot(path=str(OUT / "sixcar-zoom11.png"))

        page.evaluate("map.setZoom(14)")
        page.wait_for_timeout(300)
        markers = page.locator(".leaflet-marker-icon.train")
        six_visible = markers.nth(0).locator(".car2").evaluate(
            "e => getComputedStyle(e).display !== 'none'")
        three_count = markers.nth(1).locator(".car2").count()
        check("zoom 14 shows one second car on the 6-car marker", six_visible)
        check("zoom 14 leaves the 3-car marker with no second car", three_count == 0)
        check("zoom 14 has exactly one visible second car", visible_car2() == 1)
        page.screenshot(path=str(OUT / "sixcar-zoom14.png"))
        check("zero JS errors", not errors)
        browser.close()

    print(f"{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
