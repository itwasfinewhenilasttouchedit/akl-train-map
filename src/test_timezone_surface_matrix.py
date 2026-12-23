"""Deterministic cross-surface regression matrix. All clocks and realtime are synthetic.
GTFS stop 24:00:00 and trip identifier are taken from the AT feed documented in
../TIMEZONE_VERIFICATION.md; the other stops and dates are synthetic.
"""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Keep server imports and writes away from any production or developer DB.
_TEST_DIR = tempfile.TemporaryDirectory(prefix='timezone_matrix_')
os.environ['FEEDBACK_DB'] = str(Path(_TEST_DIR.name) / 'server-feedback.db')
os.environ['ARCHIVE_DB'] = 'off'

import agent_api
import archive
import board
import feedback
import journey
import live
import server

UTC = timezone.utc
# Label, poll UTC, due UTC, service date, GTFS departure seconds, expected wall, offset
CASES = [
    ('winter_NZST', '2027-07-15T19:50:00+00:00', '2027-07-15T20:00:00+00:00', '2027-07-16', 28800, '08:00', 12),
    ('summer_NZDT', '2027-01-15T18:50:00+00:00', '2027-01-15T19:00:00+00:00', '2027-01-16', 28800, '08:00', 13),
    ('DST_start_September', '2027-09-25T13:55:00+00:00', '2027-09-25T14:05:00+00:00', '2027-09-26', 11100, '03:05', 13),
    ('DST_end_April', '2027-04-03T13:55:00+00:00', '2027-04-03T14:05:00+00:00', '2027-04-04', 7500, '02:05', 12),
    ('before_midnight_24h_stop', '2027-07-15T11:50:00+00:00', '2027-07-15T12:00:00+00:00', '2027-07-15', 86400, '00:00', 12),
    ('prior_service_after_midnight', '2027-07-15T12:05:00+00:00', '2027-07-15T12:15:00+00:00', '2027-07-15', 87300, '00:15', 12),
]
TRIP = '257-870005-84960-2-A188B201110-afe9f285'

def dt(s):
    return datetime.fromisoformat(s)

class Matrix(unittest.TestCase):
    def run_case(self, case):
        label, now_s, due_s, service, seconds, wall, offset = case
        now, due, day = dt(now_s), dt(due_s), date.fromisoformat(service)
        trip = {'route':'S-C-201', 'dir':0, 'calls':[['A', seconds-600], ['B', seconds], ['C', seconds+600]]}
        geo = {'routes':{}, 'stops':{'A':{'name':'Alpha 1'}, 'B':{'name':'Bravo 1'}, 'C':{'name':'Charlie 1'}}, 'trips':{TRIP:trip}}
        # Map timetable ETA and GTFS instant, without realtime network.
        with patch.object(journey, '_G', geo):
            _, nxt, result, _ = live.next_after(trip, 'A', -36.8, 174.7, now.timestamp(), 0, service_date=day)
            self.assertEqual((nxt, result), ('B', due.timestamp()), label)
            rows = journey.departures_at('Bravo', now, 8)
            row = next(r for r in rows if r['trip_id'] == TRIP and r['service_date'] == service)
            self.assertEqual((row['dep'], row['mins_away']), (wall, 10), label)
            # Actual HTTP route via TestClient, no outbound AT call.
            from fastapi.testclient import TestClient
            with patch.object(journey, 'akl_now', return_value=now.astimezone(journey.AKL)), \
                 patch.object(server.board, 'movements', return_value=([], 'fixture')), \
                 patch.object(server, '_station_codes', return_value=['B']), \
                 patch.object(feedback, 'summary', return_value={}):
                response = TestClient(server.app).get('/api/departures', params={'station':'Bravo'})
                self.assertEqual(response.status_code, 200, label)
                body = response.json()
                apirow = next(r for r in body['departures'] if r['trip_id'] == TRIP and r['service_date'] == service)
                self.assertEqual(apirow['dep'], wall, label)
            async def dep(station, limit):
                return 200, body
            async def alerts():
                return {}
            ctx = agent_api.Context(state=lambda:{}, departures=dep, ferry_departures=dep,
                    stations=lambda:[], ferry_terminals=lambda:[], alerts=alerts,
                    client_ip=lambda req:'fixture', bucket=lambda value:value, admin_ok=lambda req:False)
            status, result = asyncio.run(agent_api.departures(ctx, 'Bravo'))
            self.assertEqual(status, 200, label)
            self.assertIn(wall, [r['time'] for r in result['data']['departures']], label)
            self.assertEqual(agent_api._auckland_date(now_s), now.astimezone(journey.AKL).date())
        # Actual report insertion; clock is frozen per scenario, DB temporary only.
        class Frozen(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(feedback, 'DB_PATH', Path(tmp)/'feedback.db'):
            feedback.init_db()
            with patch.object(feedback, 'datetime', Frozen):
                feedback.add_report('701', 'noise', 1)
            with sqlite3.connect(feedback.DB_PATH) as db:
                occurred = dt(db.execute('select occurred_at from reports').fetchone()[0])
            self.assertEqual(occurred.timestamp(), now.timestamp(), label)
            self.assertEqual(occurred.utcoffset(), now.astimezone(journey.AKL).utcoffset(), label)
        # Archive day/hour SQL bucket of due timestamp, explicit expected wall/offset.
        with sqlite3.connect(':memory:') as db:
            got = db.execute(f"select {archive._sql_day('?1')}, {archive._sql_hour('?1')}", (due.timestamp(),)).fetchone()
        expected_date = (due + timedelta(hours=offset)).date().isoformat()
        self.assertEqual(got, (expected_date, int(wall[:2])), label)

    def test_winter_NZST(self): self.run_case(CASES[0])
    def test_summer_NZDT(self): self.run_case(CASES[1])
    def test_DST_start_September(self): self.run_case(CASES[2])
    def test_DST_end_April(self): self.run_case(CASES[3])
    def test_before_midnight_real_AT_24h_stop(self): self.run_case(CASES[4])
    def test_prior_service_after_midnight(self): self.run_case(CASES[5])

    def test_real_AT_stop_sequence_after_midnight(self):
        # AT static rows sequence 6, 7 and 8; only the poll time/date are
        # manufactured. No assertion is made that this service ran that day.
        trip = {'calls': [['9224-94ced837', 86400],
                          ['9222-11619061', 86580],
                          ['9220-8e46eb03', 86760]]}
        now = dt('2026-12-12T11:01:00+00:00')  # 00:01 NZDT, Dec 13
        self.assertEqual(live.resolve_service_date(trip, now.timestamp()), date(2026, 12, 12))
        _, stop, due, _ = live.next_after(trip, '9224-94ced837', -36.8, 174.7,
                                         now.timestamp(), 0, service_date=date(2026, 12, 12))
        self.assertEqual((stop, due), ('9222-11619061', dt('2026-12-12T11:03:00+00:00').timestamp()))

if __name__ == '__main__':
    unittest.main()
