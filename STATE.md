## 2026-12-03 — Fleet truth, station copy and Android location prompt

Implemented Fleet audit waves 1+2: unit archive-day arithmetic uses one Pacific/Auckland day set with a render guard, Fleet loading/error/empty/no-results states are separated, freshness/warming/stale copy is visible, unit dialog Escape/focus return/trapping is covered, warning contrast is 4.38:1 on ivory and 3.73:1 on dark, row metadata is 12px, scroll position and status legend explain the list, and not-running row names are deduplicated.

Station pages now call O-W “Onehunga–West services”, dedupe neighbours by station, and render rider-facing route names in departures. Geolocation code 1 distinguishes a blocked prompt (`permissions.state == prompt`) from denied permission in both planner and ride flows, with an explicit retry and site-settings guidance.

Local gates: station/SEO/fleet/access-log/GTFS tests pass; Playwright account 46/46, Fleet change checks, and overlay checks pass. `shot_fleet.py` remains the known origin/main timeout because its local environment has no fleet fixture.
