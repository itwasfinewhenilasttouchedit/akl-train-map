# Ride verification API

All ride endpoints require the `fleet_session` cookie. Phone coordinates are used only during the decision and are not stored.

## Sign-in and account

`POST /api/auth/request` accepts `{email}` (any username field is ignored) and always returns the generic success message. The one-time link creates or finds the account by email. `POST /api/auth/consume` returns `{ok, needs_username}` and sets the session cookie.

`POST /api/auth/username` accepts `{username}` and returns `{ok, username, needs_username}`. Usernames are canonical `@name`, case-insensitive unique, and names containing `hoki` are reserved except the configured owner name. Rejections identify `invalid`, `taken`, or `reserved`.

`GET /api/auth/me` returns `{authenticated, username, needs_username, rides, rank, owner}`. Anonymous responses contain `authenticated:false`.

## Verification

`POST /api/ride/verify` accepts `{samples:[{timestamp,lat,lon,accuracy,speed?,heading?}], final?:boolean}`. It returns either:

```json
{"ok":true,"token":"...","candidates":[{"set_no":123,"unit_label":"AMP 123","line":"Southern","destination":"Britomart","coupled_with":[124],"match":{"ratio":0.98}}]}
```

or `{ok:false, reason, message}`. Reason codes are `not_signed_in`, `too_short`, `gaps`, `poor_accuracy`, `not_moving`, `no_train_nearby`, and `no_live_data` (rate limiting and invalid confirmation tokens are also reported explicitly).

A valid track spans at least 15 seconds, has no gap over 15 seconds, median accuracy at most 50 m, and net displacement at least 100 m. Each sample is matched against interpolated feed history with tolerance `75 m + accuracy`; for dead-reckoned samples beyond the newest (or before the oldest) fix, the tolerance additionally grows by `0.15 * extrapolated_seconds * train_speed_m/s`, capped at 250 m. Dead reckoning is limited to 90 seconds and falls back to velocity from the last two fixes when speed or bearing is absent. At least one feed fix must fall within the ride window ±60 seconds; samples without an eligible interpolation count as misses in the 80% threshold. Feed timestamps are corrected for the feed's `fix_age_s`, history covers at most 60 entries per set, and is independent of the optional archive database. Coupled candidates are returned once each in consist order, with their real `AMP` unit labels and a `match.ratio` rounded to two decimals.

The token is random, hashed server-side, expires after 10 minutes, is single-use, and is bound to the user and candidate set numbers. `POST /api/ride/confirm` accepts `{token,set_no}` and returns `{ok,already_ridden,set_no,rides}`. The compatibility `POST /api/fleet/{set_no}/ride` uses the same matcher restricted to that set.

With `final:false`, probes use a separate 240/hour budget and return HTTP 200 `{ok:false,reason:"need_more"}` for an incomplete short, stationary, or unmatched track without issuing a token. A match is accepted only at 80% samples plus either 30 seconds or a mean candidate distance under 60 m with six samples. The final request uses the normal 20/hour budget and retains specific failure reasons.
