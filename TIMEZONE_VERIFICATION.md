# Timezone and service-day verification

Tested implementation commit `67d3560`; no deployment or production database change. The new regression files are `src/test_timezone_surface_matrix.py` and `src/test_timezone_browser.cjs`.

## Automated results

`PYTHONPATH=src python3 -W ignore::ResourceWarning -m unittest -v test_timezone_surface_matrix test_gtfs_time test_journey_service_date test_live_service_date test_archive_tz` — **37 tests passed** under Python 3.14.9 (the fixture requires locally built `output/rail_geo.json`, `ferry_geo.json` and `timetables.json`; copied from the implementation workspace). This is the targeted suite, not a claim the complete project CI suite passed.

Each of six explicitly named cross-surface scenarios exercises map ETA computation (`live.next_after`), timetable departure generation, the actual `/api/departures` HTTP route with mocked upstream, agent departure shaping and Auckland-date conversion, report insertion into a temporary SQLite DB with a frozen clock, and archive SQL day/hour bucketing:

| Scenario | UTC now → UTC due | Expected Auckland departure |
|---|---|---|
| Winter NZST | 2027-07-15 19:50 → 20:00 | 08:00 +12 |
| Summer NZDT | 2027-01-15 18:50 → 19:00 | 08:00 +13 |
| DST start September | 2027-09-25 13:55 → 14:05 | 03:05 +13 (jump over 02:00) |
| DST end April | 2027-04-03 13:55 → 14:05 | 02:05 +12 (second 02:00 hour) |
| Before midnight, 24:00 stop | 2027-07-15 11:50 → 12:00 | 00:00 +12 |
| Prior service after midnight | 2027-07-15 12:05 → 12:15 | 00:15 +12, prior service date |

The actual AT static feed sampled by t_0817d718 (SHA-256 `a8b5c863e8361e901ffdc42a67b12f300bb05fbd446af380503f920d2c687729`) contains rail trip `257-870005-84960-2-A188B201110-afe9f285`, stop sequences 6–8 at `24:00:00`, `24:03:00`, `24:06:00`. The separate test uses these exact IDs/times to check previous-service-day selection and 00:03 ETA on a synthetic December clock. It does not assert that trip actually ran on that date. The six-scenario matrix reuses the trip ID and one 24:00 offset but uses fabricated stops, service dates and clock readings. No real realtime snapshot was obtained; upstream verification reported HTTP 401 without AT credentials.

## Browser observations

Headless Chromium 160 with Playwright 1.66: served the actual map HTML/JS locally, set browser timezone to Pacific/Auckland and froze the **browser JavaScript clock** for each instant above (host system clock was not changed). Intercepted train and departure API requests with synthetic data, blocked external resources, opened the real departure board and the real Leaflet train marker popup. The board DOM displayed respectively **08:00, 08:00, 03:05, 02:05, 00:00, 00:15**, and the marker popup displayed **arrives 10m** in all six. No uncaught page errors were observed. Thus rendering itself was observed, unlike the earlier investigation which only inferred browser display. These are injected API values, not an end-to-end browser test of live server conversion, and the map renders relative minutes rather than an absolute wall time; Python tests exercise server conversion separately. Browser clocks in the execution output advanced less than a second after the specified instants.

Browser rerun: install Playwright 1.66 and its Chromium in a writable browser directory; start `python3 -m http.server 18766 --bind 127.0.0.1 --directory web` from repo root, then run `node src/test_timezone_browser.cjs` with `PLAYWRIGHT_BROWSERS_PATH` set to that directory. The script uses localhost only and mocks all API calls. Do not run against production.

## Gaps

* Browser was not tested with a non-Auckland timezone; some UI date formatting uses the viewer's browser timezone. The above does not establish consistent Auckland wall times for overseas users.
* The actual map `/api/trains` network-to-GTFS pipeline, authenticated agent HTTP route, live AT SIRI board, and browser-to-real-backend flow were not exercised end to end. The matrix directly exercises agent logic and map ETA helper; it does not validate actual AT realtime descriptors, start-date availability or calendar exceptions. Existing rail timetable board calendar-variant limitation remains.
* Report tests cover the default occurred-at timestamp, not every user-entered ambiguous/nonexistent local time. Archive SQL bucketing is checked, with broader existing tests including a synthetic SQLite archive and DST repeated/skipped hours; this is not an assessment of historical data. Existing production fixed-offset `v_hour` remains unchanged until separately approved migration. Refer to t_55ce3ed3 for historic assessment and migration approvals.
* No changes to production systems, no migration, and no claim that historic data is safe.
