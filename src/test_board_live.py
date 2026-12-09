#!/usr/bin/env python3
"""board.to_departures: one rule decides both the time shown and `live`.

Policy (see the to_departures docstring):
  monitored AND a parseable expected time -> dep = expected,  live = True
  anything else                           -> dep = scheduled, live = False
  (a row with no usable time under that rule is dropped)

so live=False always means "dep is AT's scheduled time", the contract that
web/llms.txt gives agents and the rider UI's "(timetable)" label assumes.

Every movement below is SYNTHETIC, constructed to exercise one case. None of
it was observed in AT's live feed, and nothing here says how often each case
occurs there.
"""
import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import board  # noqa: E402

NZT = dt.timezone(dt.timedelta(hours=13))  # the offset board.to_departures uses
NOW = dt.datetime.now(dt.timezone.utc)
n_ok = 0


def check(cond, msg):
    global n_ok
    assert cond, msg
    n_ok += 1


def at(minutes: float) -> str:
    return (NOW + dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def hhmm(minutes: float) -> str:
    return (NOW + dt.timedelta(minutes=minutes)).astimezone(NZT).strftime("%H:%M")


def one(**m) -> dict:
    """The single row for one movement, or {} if it was dropped."""
    rows = board.to_departures([m], [], {}, 8)
    return rows[0] if rows else {}


# 1. Monitored with an expected time: the tracked prediction is shown as live.
r = one(monitored=True, scheduledDepartureTime=at(10), expectedDepartureTime=at(14))
check(r["live"] is True and r["dep"] == hhmm(14) and r["scheduled"] == hhmm(10),
      "monitored + expected -> expected time, live")
check(abs(r["eta_s"] - 14 * 60) <= 2, "eta from the expected time")

# 2. Expected time but NOT monitored: not a tracked prediction, so the
#    scheduled time is shown and the row is not live (used to show the
#    expected time with live=False).
r = one(monitored=False, scheduledDepartureTime=at(20), expectedDepartureTime=at(26))
check(r["live"] is False and r["dep"] == hhmm(20) == r["scheduled"],
      "expected + unmonitored -> scheduled time, not live")
check(abs(r["eta_s"] - 20 * 60) <= 2, "eta from the scheduled time when not live")
r = one(scheduledDepartureTime=at(20), expectedDepartureTime=at(26))  # monitored absent
check(r["live"] is False and r["dep"] == r["scheduled"], "monitored missing counts as unmonitored")

# 3. Monitored but no expected time (missing, empty, null, malformed or
#    without a UTC offset): nothing live to show -> scheduled, not live.
for exp in (None, "", "not-a-time", "2099-01-01T00:00:00", 12345):
    m = {"monitored": True, "scheduledDepartureTime": at(30)}
    if exp is not None:
        m["expectedDepartureTime"] = exp
    r = one(**m)
    check(r and r["live"] is False and r["dep"] == hhmm(30) == r["scheduled"],
          f"monitored without a usable expected time ({exp!r}) -> scheduled, not live")

# 4. No usable scheduled time and not live: dropped, rather than shown as an
#    unlabelled untracked estimate.
check(one(monitored=False, expectedDepartureTime=at(40)) == {}, "untracked expected-only row dropped")
check(one(monitored=True) == {} and one(monitored=False) == {}, "no times at all -> dropped")
check(one(monitored=False, scheduledDepartureTime="garbage", expectedDepartureTime=at(5)) == {},
      "malformed scheduled + untracked expected -> dropped")
# ...but a tracked prediction survives a missing scheduled time.
r = one(monitored=True, expectedDepartureTime=at(6))
check(r and r["live"] is True and r["dep"] == hhmm(6) and r["scheduled"] is None,
      "monitored expected-only row kept as live")

# 5. Already departed (by the time shown) is dropped, judged on the same time.
check(one(monitored=False, scheduledDepartureTime=at(-5), expectedDepartureTime=at(3)) == {},
      "untracked row judged gone by its scheduled time")
check(one(monitored=True, scheduledDepartureTime=at(-5), expectedDepartureTime=at(3))["live"] is True,
      "tracked late-running row kept by its expected time")

# 6. Mixed board: sorted by the time shown, and the invariant holds per row.
mv = [{"destinationDisplay": "A", "monitored": False, "scheduledDepartureTime": at(12),
       "expectedDepartureTime": at(2)},
      {"destinationDisplay": "B", "monitored": True, "scheduledDepartureTime": at(4),
       "expectedDepartureTime": at(9)},
      {"destinationDisplay": "C", "monitored": True, "scheduledDepartureTime": at(7)}]
rows = board.to_departures(mv, [], {}, 8)
check([r["dest"] for r in rows] == ["C", "B", "A"], "sorted by the time shown")
check(all(r["dep"] == r["scheduled"] for r in rows if not r["live"]),
      "invariant: live=False -> dep == scheduled")
check(all(r["live"] is (r["dest"] == "B") for r in rows), "only the tracked row is live")

print(f"test_board_live: {n_ok} checks passed (synthetic movements, not AT observations)")
