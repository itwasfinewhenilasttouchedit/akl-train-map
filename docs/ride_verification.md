# Ride verification API

All ride endpoints require the `fleet_session` cookie. Phone coordinates are used only during the decision and are not stored.

## Sign-in and account

`POST /api/auth/request` accepts `{email}` (any username field is ignored) and always returns the generic success message. The one-time link creates or finds the account by email. `POST /api/auth/consume` returns `{ok, needs_username}` and sets the session cookie.

`POST /api/auth/username` accepts `{username}` and returns `{ok, username, needs_username}`. Usernames are canonical `@name`, case-insensitive unique, and names containing `hoki` are reserved except the configured owner name. Rejections identify `invalid`, `taken`, or `reserved`.

`GET /api/auth/me` returns `{authenticated, username, needs_username, rides, rank, owner}`. Anonymous responses contain `authenticated:false`.

## Verification

`POST /api/ride/verify` accepts `{samples:[{timestamp,lat,lon,accuracy,speed?,heading?}], final?:boolean}`. It returns either:

```json
{"ok":true,"token":"...","candidates":[{"set_no":123,"unit_label":"AMP 123","line":"Southern","destination":"Britomart","coupled_with":[124],"match":{"ratio":0.98,"basis":"covered","covered":42}}]}
```

or `{ok:false, reason, message}`. Reason codes are `not_signed_in`, `too_short`, `gaps`, `poor_accuracy`, `not_moving`, `no_train_nearby`, `awaiting_feed`, and `no_live_data` (rate limiting and invalid confirmation tokens are also reported explicitly).

A valid track spans at least 15 seconds, has no gap over 15 seconds, median accuracy at most 50 m, and net displacement at least `max(50 m, 2 × median accuracy)` (a train pulling out of a platform covers only ~60 m in its first 20 s).

**Judged on covered time (2026-12-08).** AT's fixes trail the phone by 15–35 s (more with the 20 s poll), so the newest phone samples have no feed evidence yet. Each set is judged against its OWN history (a partner's fix is never borrowed). For that set, a sample is *covered* when its timestamp lies within `oldest fix − 10 s … newest fix + 10 s`:

- **Covered** samples are scored: a hit is within `150 m + accuracy + slack`, where slack for a dead-reckoned position is `0.15 × extrapolated_s × speed`, with speed floored at 15 m/s once more than 10 s from the fix (a speed-0 platform fix says nothing about how fast the train pulled away), capped at 500 m. Interpolation between fixes has no slack.
- **Uncovered** samples are never hits the ride needs. They only must not contradict the projection: within `300 m + accuracy + min(500, 0.5 × extrapolated_s × max(speed, 15 m/s))`. If fewer than 60% of uncovered samples are consistent, the set is rejected. Beyond 90 s of dead reckoning there is no projection and the sample is neutral.
- **Enough coverage** (≥ 5 covered samples spanning ≥ 8 s): the set matches when ≥ 60% of covered samples hit.
- **Little coverage**: any covered samples must still hit ≥ 60%, and then the set matches if its newest fix is within 500 m of one of the phone's first five samples and the train's heading (last moving fix, since a stationary fix reports bearing 0) is within 60° of the phone's heading (first sample → first sample 100 m away). This *anchor* rule applies to probes and the final submit alike, so a ride that starts while AT is still showing the train at the platform matches on the first probe instead of waiting for the feed.
- Otherwise, if the set's newest fix is within 1 km of the phone's start, the result is `awaiting_feed` (more polls will settle it), else `no_train_nearby`.

At least one feed fix must fall within the ride window −90/+60 seconds. Feed timestamps are corrected for the feed's `fix_age_s`, history covers at most 60 entries per set, and is independent of the optional archive database. Several candidates are fine: the rider picks the train. Candidates judged on coverage sort first, then by covered-hit ratio, then by mean distance; coupled candidates are returned once each in consist order, with their real `AMP` unit labels and `match:{ratio, basis:"covered"|"anchor", covered}` (`ratio` is over covered samples).

Why the loosening: Matt (2026-12-08) — "focus more on making it work than preventing cheating". The previous 75 m / 80% / 250 m rules judged every sample, so the dead-reckoned tail sank real rides (AMP 593 replay: every probe 30–75 s failed). `src/test_ride_replay.py` replays that ride from archive rows; `src/test_ride_match.py` keeps the coupled front/rear fixtures.

The token is random, hashed server-side, expires after 10 minutes, is single-use, and is bound to the user and candidate set numbers. `POST /api/ride/confirm` accepts `{token,set_no}` and returns `{ok,already_ridden,set_no,rides}`. The compatibility `POST /api/fleet/{set_no}/ride` uses the same matcher restricted to that set.

With `final:false`, probes use a separate 240/hour budget and return HTTP 200 `{ok:false,reason:"need_more",underlying,message}` for a short, stationary, unmatched, `awaiting_feed` or `no_live_data` track without issuing a token. The final request uses the normal 20/hour budget and retains specific failure reasons (`awaiting_feed` is reported as such).

**Timing / AT lag (client-side resubmission).** The web client (`startRide()` in `web/index.html`) has one scheduler: GPS callbacks only record samples; a probe goes every 5 s from 15 s; the copy reads "Matching to live train data — can take up to a minute. Keep this screen open."; after 60 s it switches to "Still matching — live train positions are running behind. We'll keep trying for up to 3 minutes. Keep this screen open."; a single `final:true` submit is sent at 3 minutes, and its error is shown without a second POST. The server does not hold requests waiting for the next poll: lag is absorbed by the client continuing to probe (each probe re-runs the match on the newest history). On the 593 archive replay (phone started every 7 s across 07:10–07:20Z, real poll timing), 39 of 65 starts matched on the first probe (15 s) and 44 by 20 s; the slow ones were started while the train was still dwelling at a platform, the slowest at 70 s.
