"""Public day trip pages and timetable-selection regressions."""
from datetime import date
import re
import unittest
from urllib.parse import urlsplit

from test_seo import MetaParser, TestClient, server


class DayTripTests(unittest.TestCase):
    def test_public_guides_citations_sitemap_and_links(self):
        client = TestClient(server.app)
        hub = client.get('/day-trips', follow_redirects=False)
        self.assertEqual(hub.status_code, 200)
        sitemap = client.get('/sitemap.xml').text
        home = client.get('/').text
        menu = home.split('<div id="menu"', 1)[1].split('<!-- Falling blossom', 1)[0]
        self.assertIn('href="/day-trips">Day trips</a>', menu)
        self.assertEqual(sitemap.count('<loc>https://hoki.co.nz/day-trips'), 5)
        for slug in ('cornwall-park', 'newmarket-domain', 'devonport', 'waiheke'):
            with self.subTest(slug=slug):
                path = '/day-trips/' + slug
                self.assertIn(f'href="{path}"', hub.text)
                body = client.get(path)
                self.assertEqual(body.status_code, 200)
                head = MetaParser()
                head.feed(body.text)
                self.assertEqual(head.h1, 1)
                self.assertEqual(head.canonical, 'https://hoki.co.nz' + path)
                self.assertIn(f'<loc>{head.canonical}</loc>', sitemap)
                self.assertEqual(body.text.count('>Source: '), 3)
                self.assertIn('16 December 2026', body.text)
                self.assertIn('CC BY 4.0', body.text)
                self.assertIn('Auckland Transport journey planner', body.text)
                for link in re.findall(r'href="(/[^"]+)"', body.text):
                    if link.startswith(('/station/', '/terminal/', '/ferry/', '/line/')):
                        target = urlsplit(link).path
                        self.assertEqual(client.get(target, follow_redirects=False).status_code, 200, target)
        self.assertEqual(client.get('/day-trips/hamilton').status_code, 404)
        self.assertEqual(client.get('/day-trips/waiheke?date=20261219').status_code, 400)
        self.assertNotIn('min scheduled ride', client.get('/day-trips/waiheke?date=2099-01-01').text)

    def test_repeat_calls_and_ferry_patterns(self):
        ride = server.pages.day_trips.ride_patterns
        rail = {'names': ['Newmarket', 'Waitemata', 'Newmarket'],
                'profiles': [[0, 7, 20], [0, 7, None]], 'trips': [[500, 0, 1], [520, 1, 1]]}
        self.assertEqual(ride(rail, 0, 'Waitemata', 'Newmarket'), {(): {13}})
        self.assertEqual(ride(rail, 1, 'Waitemata', 'Newmarket'), {})
        ferry = {'names': ['Downtown', 'Devonport', 'Waiheke'],
                 'profiles': [[0, None, 40], [0, 12, 50]], 'trips': [[600, 0, 1], [650, 1, 1]]}
        self.assertEqual(ride(ferry, 0, 'Downtown', 'Waiheke'), {(): {40}, ('Devonport',): {50}})
        self.assertEqual(ride(ferry, 0, 'Waiheke', 'Downtown'), {})

    def test_service_dates_and_exceptions(self):
        choose = server.pages.day_trips.schedule_group
        data = {'window': ['2026-12-19', '2026-12-30']}
        entry = {'groups': [{'slug': 'weekday', 'days': [0, 1, 2, 3, 4]},
                            {'slug': 'saturday', 'days': [5]}],
                 'exceptions': [['2026-12-24', 'other'], ['2026-12-25', 'none'],
                                ['2026-12-28', 'saturday']]}
        for value, group, text in [(19, 1, ''), (20, None, 'No regular timetable'),
                                   (22, 0, ''), (24, None, 'special timetable'),
                                   (25, None, 'No scheduled service'), (28, 1, ''),
                                   (31, None, 'No published timetable')]:
            result, reason = choose(data, entry, date(2026, 12, value))
            self.assertEqual(result, group)
            self.assertIn(text, reason)


if __name__ == '__main__':
    unittest.main()
