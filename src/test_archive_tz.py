"""Archive local time and the v_hour schema rule."""
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import archive

OLD_VIEW = ("CREATE VIEW v_hour AS SELECT date(ts,'unixepoch','+13 hours') AS day "
            "FROM obs GROUP BY day")


def view(a):
    return a._db.execute("select sql from sqlite_master where name='v_hour'").fetchone()[0]


class VHour(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'a.db'
        a = archive.Archive(self.path)
        a.open()
        a.close()

    def tearDown(self):
        self.tmp.cleanup()

    def alter(self, *statements):
        with sqlite3.connect(self.path) as db:
            for s in statements:
                db.execute(s)

    def reopen(self):
        a = archive.Archive(self.path)
        a.open()
        self.addCleanup(a.close)
        return a

    def test_existing_view_is_left_alone(self):
        self.alter('DROP VIEW v_hour', OLD_VIEW)
        self.assertEqual(view(self.reopen()), OLD_VIEW)

    def test_existing_view_survives_a_column_migration(self):
        self.alter('DROP VIEW v_hour', 'DROP VIEW v_train', 'DROP VIEW v_obs_unit',
                   OLD_VIEW, 'ALTER TABLE obs DROP COLUMN skipped',
                   'ALTER TABLE poll DROP COLUMN source')
        a = self.reopen()
        self.assertEqual(view(a), OLD_VIEW)
        self.assertIn('skipped', [r[1] for r in a._db.execute('PRAGMA table_info(obs)')])
        a._db.execute('select count(*) from v_train').fetchone()

    def test_missing_view_is_created(self):
        self.alter('DROP VIEW v_hour')
        self.assertNotIn('+13 hours', view(self.reopen()))

    def test_explicit_replacement(self):
        self.alter('DROP VIEW v_hour', OLD_VIEW)
        a = self.reopen()
        a.replace_v_hour()
        self.assertNotIn('+13 hours', view(a))
        a._db.execute('select day, hour, fixes from v_hour').fetchall()


class LocalTime(unittest.TestCase):
    def test_epoch_for_winter_and_summer(self):
        for day, iso in (('2027-07-16', '2027-07-16T16:00:00+12:00'),
                         ('2027-01-16', '2027-01-16T16:00:00+13:00')):
            self.assertEqual(archive._epoch_for(day, 16),
                             datetime.fromisoformat(iso).timestamp())

    def test_winter_rows_bucket_by_auckland_day(self):
        a = archive.Archive(':memory:')
        a.open()
        self.addCleanup(a.close)
        t = int(datetime.fromisoformat('2027-07-15T23:30:00+12:00').timestamp())
        a.record({'ts': t, 'trains': [{'unit': 'AMP 701', 'lat': 0, 'lon': 0}]})
        self.assertEqual([d['day'] for d in a.day_series()], ['2027-07-15'])
        self.assertEqual(a.day_summary('2027-07-15')['days'][0]['hours'][0]['hour'], 23)
        self.assertEqual(a.day_summary('2027-07-15')['timezone'], 'Pacific/Auckland')


if __name__ == '__main__':
    unittest.main()
