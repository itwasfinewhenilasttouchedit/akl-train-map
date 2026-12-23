"""The one timezone helper: GTFS origin, civil midnight, SQL bucketing."""
import sqlite3
import unittest
from datetime import date, datetime, timedelta, timezone

import gtfs_time

UTC = timezone.utc


def ts(iso):
    return datetime.fromisoformat(iso).timestamp()


class Origin(unittest.TestCase):
    def test_origin_is_noon_minus_twelve_elapsed_hours(self):
        for day, origin in (
                (date(2027, 7, 16), '2027-07-16T00:00:00+12:00'),
                (date(2027, 1, 16), '2027-01-16T00:00:00+13:00'),
                (date(2027, 9, 26), '2027-09-25T23:00:00+12:00'),   # spring forward
                (date(2027, 4, 4), '2027-04-04T01:00:00+13:00')):   # fall back
            self.assertEqual(gtfs_time.service_day_origin(day).timestamp(), ts(origin), day)

    def test_over_24h_is_not_wrapped(self):
        self.assertEqual(gtfs_time.instant(date(2027, 7, 15), 100800),
                         ts('2027-07-16T04:00:00+12:00'))

    def test_service_day_start_is_civil_midnight(self):
        for day in (date(2027, 4, 4), date(2027, 9, 26)):
            start = gtfs_time.service_day_start(day)
            self.assertEqual((start.date(), start.hour, start.minute), (day, 0, 0))

    def test_start_date_parsing(self):
        self.assertEqual(gtfs_time.gtfs_date('20271231'), date(2027, 12, 31))
        for bad in ('', None, '2027-12-31', '20271341', '2027123', 'x0271231'):
            self.assertIsNone(gtfs_time.gtfs_date(bad), bad)


class Sql(unittest.TestCase):
    def test_sql_matches_zoneinfo_every_half_hour_around_transitions(self):
        db = sqlite3.connect(':memory:')
        query = f"select {gtfs_time.sql_day('?1')}, {gtfs_time.sql_hour('?1')}"
        for start in (datetime(2026, 9, 25, tzinfo=UTC), datetime(2027, 4, 2, tzinfo=UTC),
                      datetime(2027, 9, 24, tzinfo=UTC), datetime(2030, 4, 5, tzinfo=UTC)):
            for half in range(4 * 48):
                t = start + timedelta(minutes=30 * half)
                local = t.astimezone(gtfs_time.AKL)
                self.assertEqual(db.execute(query, (t.timestamp(),)).fetchone(),
                                 (local.date().isoformat(), local.hour), t)


if __name__ == '__main__':
    unittest.main()
