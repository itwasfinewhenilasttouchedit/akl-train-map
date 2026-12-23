# Timezone and service-day verification

Rebuilt from main `82db832` (the earlier implementation, `67d3560`, was lost).
Nothing here was deployed and no production database was read or written.

## What the code does

- `src/gtfs_time.py` is the one helper: IANA `Pacific/Auckland`, GTFS origin at
  local noon minus 12 elapsed hours, civil midnight for calendar days.
- A service date is named only when the trip's calendar, realtime `start_date`,
  stop event and scheduled span leave exactly one candidate. Otherwise map and
  ferry ETAs are null (`date_unsettled` counts in-service trains affected).
- A rail stop event at a stop we cannot place blanks the ETA only when AT names no
  `start_date`. With a named date the calendar confirms, the ETA is the
  timetable plus AT's delay; if AT sent no delay it is the bare timetable and is
  not marked as a live prediction.
  With no stop table loaded, no event is flagged.
- The rail board and planner skip dates the calendar says do not run. Where the
  calendar cannot say (outside the feed window, unverifiable service) they still
  list the scheduled service, as before.

## Automated checks

Run by CI (`.github/workflows/deploy.yml`, unit step):
`test_gtfs_time.py`, `test_service_date.py`, `test_timezone_surface_matrix.py`,
`test_archive_tz.py`. All clocks and realtime records in them are synthetic. The
matrix reuses one real AT trip id and its 24:00/24:03/24:06 calls; it does not
assert that the trip ran on those dates.

Not in CI (needs Playwright): `src/test_timezone_browser.cjs`. Serve `web/` with
`python3 -m http.server 18766 --bind 127.0.0.1 --directory web`, then
`node src/test_timezone_browser.cjs`. It uses localhost only and mocks the API.

## Rollout notes

- **Order: app first, then feed.** The app before this change drops the next stop
  and ETA of any train whose record carries the unplaceable flag, so do not
  deploy the new feed first, and roll the feed back before the app. Check the
  feed's mounted `rail_geo.json` exists and is current before redeploying it.
- **Feed service:** `start_date`, `schedule_relationship` and the unplaceable
  event flag reach the app in feed mode only after `akl-feed` is redeployed.
  Until then the vehicle descriptor and the schedule span are the evidence.
- **Geometry:** `rail_geo.json` now carries per-trip `service` and running
  dates. A last-good file from an older build has none, so no calendar filtering
  happens with it.
- **`v_hour`:** opening an archive never replaces an existing view, so a live
  database keeps its fixed +13 definition. After approval, with a verified
  backup and a tested rollback:
  `python -c "import archive; a=archive.Archive('/data/archive.db'); a.open(); a.replace_v_hour()"`.
  The new view spells out DST transitions for 2025-2045; rebuild it if the zone
  rules change.
- **Historic rows** (`obs.eta_s` one day high, `trip_delay` dedupe gaps) are not
  repaired by this change.

## Not verified

- No live AT snapshot was run through this code. The sample in
  `docs/api_census.json` has `start_date` on every trip descriptor. Unknown:
  whether the event tolerances (10 min with a delay, 3 h maximum age) suit AT's
  data, and which date AT sends for a trip after midnight. Watch
  `date_unsettled` after deploy.
- Browser with a non-Auckland timezone; live AT SIRI board; end-to-end browser
  against a real backend; Docker image build and credentialed render gates.
- Eventfinda's naive timestamps are still read as UTC.
