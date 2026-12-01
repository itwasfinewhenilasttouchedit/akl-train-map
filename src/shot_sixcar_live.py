#!/usr/bin/env python3
"""Live gate for six-car map markers against the production train feed."""
import json
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8763"
PROD = "https://hoki.co.nz"
OUT = Path(__file__).resolve().parent.parent / "output"
OUT.mkdir(exist_ok=True)


def main():
    with sync_playwright() as p:
        request = p.request.new_context()
        try:
            response = request.get(PROD + "/api/trains", timeout=15000)
            if not response.ok:
                print(f"SKIP production feed HTTP {response.status}")
                return 0
            snapshot = response.json()
        except Exception as exc:
            print(f"SKIP production feed unreachable: {exc}")
            return 0
        services = snapshot.get("services") or []
        six = [s for s in services if int(s.get("cars") or 0) == 6]
        if not six:
            print("SKIP production feed has 0 six-car services")
            return 0
        expected_ids = {str(s.get("lead_id")) for s in six}
        trains = snapshot.get("trains") or []
        train_ids = {str(t.get("id")) for t in trains}
        expected_drawn = len(expected_ids & train_ids)

        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        def route_api(route):
            req = route.request
            if req.method != "GET":
                route.abort()
                return
            path = req.url.split(PROD, 1)[-1] if PROD in req.url else req.url.split("127.0.0.1:8763", 1)[-1]
            if path == "/api/trains":
                route.fulfill(status=200, content_type="application/json", body=json.dumps(snapshot))
                return
            try:
                upstream = request.get(PROD + path, timeout=15000)
                route.fulfill(status=upstream.status, headers={"content-type": "application/json"}, body=upstream.body())
            except Exception:
                route.abort()

        page.route("**/api/**", route_api)
        try:
            page.goto(BASE + "/?test=sixcar-live", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_function("() => typeof markers !== 'undefined' && markers.size > 0", timeout=15000)
            page.wait_for_timeout(500)
            page.evaluate("map.setZoom(14)")
            page.wait_for_timeout(500)
            counts = page.evaluate("""(ids) => {
              const all = [...document.querySelectorAll('.leaflet-marker-icon.train')];
              const leadIds = [...markers.values()].map(m => String(m._t && m._t.id));
              const drawn = ids.filter(id => leadIds.includes(id)).length;
              return {car2: all.filter(m => m.querySelector('.car2')).length,
                      total: all.length, drawn, leadIds};
            }""", sorted(expected_ids))
            page.screenshot(path=str(OUT / "sixcar-live-z14.png"))
            page.evaluate("map.setZoom(11)")
            page.wait_for_timeout(500)
            hidden = page.locator(".leaflet-marker-icon.train .car2").evaluate_all(
                "els => els.every(e => getComputedStyle(e).display === 'none')")
            print(f"six-car services: {len(six)}")
            print(f"drawn six-car leads: {counts['drawn']}")
            print(f".car2 markers z14/total: {counts['car2']}/{counts['total']}")
            print(f"z11 hidden: {hidden}")
            ok = counts["drawn"] == len(six) == counts["car2"] and hidden and not errors
            return 0 if ok else 1
        finally:
            browser.close()
            request.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
