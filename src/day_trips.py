"""Source-checked local itineraries and date-aware baked timetable legs."""
import json
from pathlib import Path

import timetables as tt

CHECKED = '2026-12-16'
GUIDES = json.loads(Path(__file__).with_suffix('.json').read_text(encoding='utf-8'))
PLANNER = 'https://at.govt.nz/bus-train-ferry/journey-planner'


def schedule_group(data, entry, day):
    """Return (group index, reason); never substitute the normal day for an exception."""
    window = [tt.parse(value) for value in data.get('window', ())]
    if len(window) != 2 or not all(window) or not window[0] <= day <= window[1]:
        return None, 'No published timetable in this build for that date.'
    override = dict(entry.get('exceptions', ())).get(day.isoformat())
    if override == 'none':
        return None, 'No scheduled service on this date.'
    if override == 'other':
        return None, 'A special timetable applies; check the Auckland Transport journey planner.'
    for i, group in enumerate(entry['groups']):
        if (group['slug'] == override if override is not None else day.weekday() in group['days']):
            return i, ''
    return None, 'No regular timetable for this date; check the Auckland Transport journey planner.'


def ride_patterns(direction, group, origin, destination):
    """Group actual rows by intermediate calls, not by the full grid's slots."""
    patterns = {}
    for row in tt.rows(direction, group):
        board = dep = None
        for i, (name, minute) in enumerate(zip(direction['names'], row)):
            if minute is None:
                continue
            if name == origin:
                board, dep = i, minute
            elif name == destination and board is not None and dep is not None and minute > dep:
                via = tuple(n for n, t in zip(direction['names'][board + 1:i],
                                               row[board + 1:i]) if t is not None)
                patterns.setdefault(via, set()).add(minute - dep)
                break
    return patterns


def selected_date(value, today):
    """Use the civil date shown in the date picker, or today's Auckland date."""
    if not value:
        return today
    day = tt.parse(value)
    if day is None or day.isoformat() != value:
        return None
    return day
