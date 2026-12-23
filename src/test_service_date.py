"""Service-date reconciliation: a date is named only when the evidence settles it.

All clocks, calendars and realtime records here are synthetic.
"""
import asyncio
import os
import time
import unittest
from datetime import date, datetime
from unittest.mock import patch

os.environ['ARCHIVE_DB'] = 'off'

import gtfs_time
import journey
import live

D11, D12 = date(2026, 12, 11), date(2026, 12, 12)
CALLS = [['A', 86400], ['B', 87600]]                      # 24:00, 24:20
TRIP = {'calls': CALLS, 'service': 'S', 'route': 'S-C', 'head': 'B'}
STOPS = {'A': {'name': 'Alpha 1', 'lat': -36.80, 'lon': 174.70},
         'B': {'name': 'Bravo 1', 'lat': -36.81, 'lon': 174.71},
         'Z': {'name': 'Zulu 1', 'lat': -36.90, 'lon': 174.80}}
NOW = datetime.fromisoformat('2026-12-12T00:10:00+13:00').timestamp()


def cal(*days, window=('2026-12-01', '2026-12-31'), unknown=()):
    return {'service_dates': {'S': [d.isoformat() for d in days]},
            'calendar_window': list(window), 'service_unknown': list(unknown)}


DAILY = cal(*[date(2026, 12, n) for n in range(1, 32)])


def resolve(now=NOW, calendar=DAILY, trip=TRIP, **kw):
    return live.resolve_service_date(trip, now, calendar=calendar, **kw)


def event(code='A', at='2026-12-12T00:02:00+13:00', delay=120):
    return {'code': code, 't': datetime.fromisoformat(at).timestamp(), 'delay': delay}


class Reconcile(unittest.TestCase):
    def test_span_alone_picks_the_previous_service_day(self):
        self.assertEqual(resolve(), D11)

    def test_matching_descriptor(self):
        self.assertEqual(resolve(start_dates=['20261211']), D11)

    def test_descriptor_for_next_day_instance_is_refused(self):
        self.assertIsNone(resolve(start_dates=['20261212']))

    def test_malformed_or_conflicting_descriptors(self):
        self.assertIsNone(resolve(start_dates=['2026-12-11']))
        self.assertIsNone(resolve(start_dates=['20261211', '20261212']))

    def test_inactive_service_date(self):
        calendar = cal(date(2026, 12, 10), D12)           # not the 11th
        self.assertIsNone(resolve(calendar=calendar))
        self.assertIsNone(resolve(calendar=calendar, start_dates=['20261211']))
        self.assertIsNone(resolve(calendar=calendar, event=event()))

    def test_exception_only_addition(self):
        self.assertEqual(resolve(calendar=cal(D11)), D11)

    def test_unverifiable_calendar(self):
        self.assertIsNone(resolve(calendar=cal(D11, unknown=('S',))))
        self.assertIsNone(resolve(calendar=cal(D11, window=('2026-12-12', '2026-12-31'))))
        self.assertIsNone(resolve(calendar={'calendar_problems': ['broken']}))

    def test_event_on_the_trip(self):
        self.assertEqual(resolve(event=event()), D11)

    def test_event_stop_not_on_the_trip(self):
        self.assertIsNone(resolve(event=event(code='Z')))

    def test_event_time_that_matches_no_instance(self):
        self.assertIsNone(resolve(event=event(at='2026-12-11T22:00:00+13:00', delay=0)))

    def test_stale_event_from_yesterdays_run(self):
        self.assertIsNone(resolve(event=event(at='2026-12-11T00:02:00+13:00')))

    def test_event_disagrees_with_descriptor(self):
        self.assertIsNone(resolve(event=event(), start_dates=['20261210']))

    def test_added_and_unscheduled_trips(self):
        for relationship in (1, '2', 'ADDED'):
            self.assertIsNone(resolve(relationship=relationship), relationship)

    def test_outside_every_scheduled_span(self):
        noon = datetime.fromisoformat('2026-12-12T12:00:00+13:00').timestamp()
        self.assertIsNone(resolve(now=noon))


class LiveSurface(unittest.TestCase):
    def test_next_after_and_next_call_give_no_eta_without_a_date(self):
        with patch.object(live, 'STOPS', STOPS):
            prev, nxt, due, _ = live.next_after(TRIP, 'A', -36.8, 174.7, NOW, 0, service_date=None)
            self.assertEqual((prev, nxt, due), ('A', 'B', None))
            _, nxt, due, _ = live.next_call(TRIP, -36.8, 174.7, NOW, service_date=None)
            self.assertEqual((nxt, due), ('B', None))

    def collect(self, start_date=None, stop_id='sa', event_iso='2026-12-12T00:02:00+13:00',
                delay=120, trip_delay=None, label=None, sched=TRIP):
        now = time.time()
        trip = {'trip_id': 'T', 'route_id': 'S-C-201'}
        if start_date:
            trip['start_date'] = start_date
        vehicles = [{'vehicle': {'trip': trip, 'vehicle': {'label': 'AMP 701'},
                                 'position': {'latitude': -36.8, 'longitude': 174.7},
                                 'timestamp': now}}]
        when = datetime.fromisoformat(event_iso).timestamp()
        event = {'time': when, **({} if delay is None else {'delay': delay})}
        update = {'trip': {'trip_id': 'T'}, 'stop_time_update': {
            'stop_id': stop_id, 'departure': event}}
        if trip_delay is not None:
            update['delay'] = trip_delay
        if label:
            update['vehicle'] = {'label': label}
        updates = [{'trip_update': update}]

        async def fetch(_key):
            return vehicles, updates

        class Clock:
            @staticmethod
            def time():
                return NOW
        vehicles[0]['vehicle']['timestamp'] = NOW
        with patch.object(live, 'STOPS', STOPS), patch.object(live, 'TRIPS', {'T': sched}), \
             patch.object(live, 'GEO', DAILY), patch.object(live, 'STOP_IDS', {'sa': 'A'}), \
             patch.object(live, 'time', Clock), patch.object(live, 'api_key', return_value='k'), \
             patch.object(live, 'fetch_both', fetch), \
             patch.object(live.feed_client, 'enabled', return_value=False):
            return asyncio.run(live.collect())

    def test_map_eta_when_settled(self):
        data = self.collect('20261211')
        self.assertEqual(data['trains'][0]['eta_s'], 720)      # 00:20 + 2 min - 00:10
        self.assertEqual(data['date_unsettled'], 0)

    def test_named_date_survives_an_unplaceable_event(self):
        # AT names the date and the calendar agrees: same ETA as at a known
        # stop, AT's delay included, with or without a unit label.
        for label in (None, 'AMP 701'):
            data = self.collect('20261211', stop_id='unknown', label=label)
            train = data['trains'][0]
            self.assertEqual((train['eta_s'], train['delay_s'], train['predicted']),
                             (720, 120, True), label)
            self.assertEqual(data['date_unsettled'], 0)
        # A named date the calendar or clock refuses still gives no ETA.
        data = self.collect('20261212', stop_id='unknown')
        self.assertIsNone(data['trains'][0]['eta_s'])

    def test_late_train_at_an_unplaceable_stop_keeps_its_next_stop(self):
        # 30 min late, standing at A: B is next, due 23:43 + 30 min. On the bare
        # timetable the clock has already passed B and C and would pick D.
        sched = {**TRIP, 'calls': [['A', 85200], ['B', 85380], ['C', 86400], ['D', 87600]]}
        stops = {**STOPS, 'C': {'name': 'Charlie 1', 'lat': -36.82, 'lon': 174.72},
                 'D': {'name': 'Delta 1', 'lat': -36.83, 'lon': 174.73}}
        with patch.dict(STOPS, stops):
            for label in (None, 'AMP 701'):
                for source in ({'delay': 1800}, {'delay': None, 'trip_delay': 1800}):
                    for stop_id in ('sa', 'unknown'):
                        train = self.collect('20261211', stop_id=stop_id, label=label, sched=sched,
                                             event_iso='2026-12-12T00:10:00+13:00',
                                             **source)['trains'][0]
                        self.assertEqual(
                            (train['to'], train['eta_s'], train['delay_s'], train['predicted']),
                            ('Bravo', 180, 1800, True), (label, source, stop_id))

    def test_unplaceable_event_without_a_delay_is_not_a_live_prediction(self):
        for label in (None, 'AMP 701'):
            train = self.collect('20261211', stop_id='unknown', delay=None, label=label)['trains'][0]
            self.assertEqual((train['eta_s'], train['delay_s'], train['predicted']),
                             (600, None, False), label)

    def test_map_eta_is_none_when_unsettled(self):
        for kw in ({'start_date': '20261212'}, {'stop_id': 'unknown'},
                   {'event_iso': '2026-12-11T00:02:00+13:00'}):
            data = self.collect(**kw)
            self.assertIsNone(data['trains'][0]['eta_s'], kw)
            self.assertEqual(data['date_unsettled'], 1, kw)


class UpdateRecords(unittest.TestCase):
    def index(self, **stu):
        entity = {'trip_update': {'trip': {'trip_id': 'T', 'start_date': '20261211'}}}
        if stu:
            entity['trip_update']['stop_time_update'] = stu
        with patch.object(live, 'STOP_IDS', {'sa': 'A'}):
            return live.index_updates([entity]).get('T')

    def test_provenance_is_kept_and_unplaceable_events_flagged(self):
        when = {'time': NOW - 60, 'delay': 0}
        self.assertEqual(self.index(stop_id='sa', departure=when)['start_date'], '20261211')
        self.assertTrue(self.index(stop_id='nope', departure=when)['unmatched'])

    def test_no_stop_table_flags_nothing(self):
        # Without a stop table every event is unplaceable: our gap, not AT's.
        entity = {'trip_update': {'trip': {'trip_id': 'T'}, 'stop_time_update': {
            'stop_id': 'sa', 'departure': {'time': NOW - 60, 'delay': 0}}}}
        with patch.object(live, 'STOP_IDS', {}):
            self.assertEqual(live.index_updates([entity]), {})

    def test_unplaceable_record_keeps_the_latest_delay(self):
        events = [{'stop_id': 'x', 'departure': {'time': NOW - 60, 'delay': 300}},
                  {'stop_id': 'y', 'departure': {'time': NOW - 600, 'delay': 90}}]
        for label in ({}, {'vehicle': {'label': 'AMP 701'}}):
            for order in (events, events[::-1]):
                entity = {'trip_update': {'trip': {'trip_id': 'T'}, 'delay': 5,
                                          'stop_time_update': order, **label}}
                with patch.object(live, 'STOP_IDS', {'sa': 'A'}):
                    self.assertEqual(live.index_updates([entity])['T']['delay'], 300)

    def test_unplaceable_update_does_not_spoil_a_good_one(self):
        def entity(stop_id, **extra):
            return {'trip_update': {'trip': {'trip_id': 'T'}, 'stop_time_update': {
                'stop_id': stop_id, 'departure': {'time': NOW - 60, 'delay': 0}}, **extra}}
        labelled = {'vehicle': {'label': 'AMP 701'}}
        for extra in ({}, labelled):
            for order in (('sa', 'nope'), ('nope', 'sa')):
                with patch.object(live, 'STOP_IDS', {'sa': 'A'}):
                    rec = live.index_updates([
                        entity(s, **(extra if s == 'nope' else {})) for s in order])['T']
                self.assertEqual(rec['code'], 'A', (extra, order))
                self.assertNotIn('unmatched', rec, (extra, order))

    def test_a_bare_descriptor_adds_no_record(self):
        # A record counts as a reporting trip (map next stop, feed poll rate).
        self.assertIsNone(self.index())


class Board(unittest.TestCase):
    GEO = {'stops': STOPS, 'routes': {},
           'trips': {'T': {'route': 'S-C', 'dir': 0, 'service': 'S',
                           'calls': [['A', 86400], ['B', 87600]]}}}

    def rows(self, calendar, now='2026-12-11T23:50:00+13:00'):
        with patch.object(journey, '_G', {**self.GEO, **calendar}):
            when = datetime.fromisoformat(now)
            return (journey.departures_at('Alpha', when),
                    journey.plan('Alpha', 'Bravo', when)['departures'])

    def test_plan_echoes_the_stations_asked_for(self):
        with patch.object(journey, '_G', {**self.GEO, **cal(D11)}):
            plan = journey.plan('Alpha', 'Bravo', datetime.fromisoformat('2026-12-11T23:50:00+13:00'))
        self.assertEqual((plan['origin'], plan['dest']), ('Alpha', 'Bravo'))

    def test_rail_board_and_planner_follow_the_calendar(self):
        for rows in self.rows(cal(D11)):
            self.assertEqual([(r['dep'], r['service_date'], r['mins_away']) for r in rows],
                             [('00:00', '2026-12-11', 10)])
        for rows in self.rows(cal(D12)):
            self.assertEqual(rows, [])


if __name__ == '__main__':
    unittest.main()
