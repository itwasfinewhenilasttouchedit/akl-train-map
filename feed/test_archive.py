import asyncio
import tempfile
import json
import os
from pathlib import Path
from archive import Archive
from live import STOP_IDS, index_cancellations, index_updates
import feed as feed_module
from feed import split_entities, next_interval, rail_vehicle_entities, serviceinfo_pause


def test_serviceinfo_pause_active_is_20_seconds(monkeypatch):
 sleeps = []
 async def fake_sleep(seconds): sleeps.append(seconds)
 monkeypatch.setattr(feed_module.asyncio, 'sleep', fake_sleep)
 feed_module.REALTIME_STATE['mode'] = 'active'
 asyncio.run(serviceinfo_pause())
 assert sleeps == [20]


def test_serviceinfo_pause_idle_ends_at_idle_interval(monkeypatch):
 now = [0]
 sleeps = []
 class Clock:
  def time(self): return now[0]
 async def fake_sleep(seconds):
  sleeps.append(seconds); now[0] += seconds
 monkeypatch.setenv('FEED_IDLE_INTERVAL_S', '10')
 monkeypatch.setattr(feed_module.asyncio, 'get_running_loop', lambda: Clock())
 monkeypatch.setattr(feed_module.asyncio, 'sleep', fake_sleep)
 feed_module.REALTIME_STATE['mode'] = 'idle'
 asyncio.run(serviceinfo_pause())
 assert sleeps == [5, 5]
 assert now[0] == 10


def test_serviceinfo_pause_idle_wakes_when_active(monkeypatch):
 now = [0]
 sleeps = []
 class Clock:
  def time(self): return now[0]
 async def fake_sleep(seconds):
  sleeps.append(seconds); now[0] += seconds; feed_module.REALTIME_STATE['mode'] = 'active'
 monkeypatch.setenv('FEED_IDLE_INTERVAL_S', '10')
 monkeypatch.setattr(feed_module.asyncio, 'get_running_loop', lambda: Clock())
 monkeypatch.setattr(feed_module.asyncio, 'sleep', fake_sleep)
 feed_module.REALTIME_STATE['mode'] = 'idle'
 asyncio.run(serviceinfo_pause())
 assert sleeps == [5]
 assert now[0] == 5


def test_next_interval_idle_without_rail_trips():
 assert next_interval([], {}) == 120


def test_next_interval_active_with_vehicle_trip():
 vehicle = {'vehicle': {'vehicle': {'label': 'AMP 552'}, 'trip': {'trip_id': 'T1'}}}
 assert next_interval([vehicle], {}) == 20


def test_next_interval_active_with_tripupdate():
 assert next_interval([], {'T1': {}}) == 20


def test_next_interval_environment_overrides(monkeypatch=None):
 old_active, old_idle = os.environ.get('FEED_ACTIVE_INTERVAL_S'), os.environ.get('FEED_IDLE_INTERVAL_S')
 try:
  os.environ['FEED_ACTIVE_INTERVAL_S'] = '7'; os.environ['FEED_IDLE_INTERVAL_S'] = '11'
  assert next_interval([], {}) == 11
  assert next_interval([{'vehicle': {'trip': {'trip_id': 'T1'}}}], {}) == 7
 finally:
  for key, value in (('FEED_ACTIVE_INTERVAL_S', old_active), ('FEED_IDLE_INTERVAL_S', old_idle)):
   if value is None: os.environ.pop(key, None)
   else: os.environ[key] = value


def test_rail_filter_keeps_parked_amp_ferry_and_drops_bus():
 parked = {'vehicle': {'vehicle': {'label': 'AMP        552'}, 'trip': {}}}
 ferry = {'vehicle': {'vehicle': {'id': 'boat-1', 'label': 'Te Maki'},
                      'trip': {'route_id': 'DEV-209', 'trip_id': 'F1'}}}
 bus = {'vehicle': {'vehicle': {'label': 'NB 1234'}, 'trip': {'route_id': ''}}}
 assert rail_vehicle_entities([parked, ferry, bus]) == [parked, ferry]


def test_combined_entities_split_by_type():
 entities = [
  {'vehicle': {'vehicle': 'AMP 701'}}, {'vehicle': {'vehicle': 'AMP 702'}},
  {'trip_update': {'trip': {'trip_id': 'T1'}}},
 {'trip_update': {'trip': {'trip_id': 'T2'}}},
  {'alert': {'header_text': {'translation': [{'text': 'x'}]}}},
 ]
 parts = split_entities(entities)
 assert len(parts['vehicles']) == 2
 assert len(parts['tripupdates']) == 2
 assert len(parts['alerts']) == 1
 assert all('vehicle' in e for e in parts['vehicles'])
 assert all('trip_update' in e for e in parts['tripupdates'])
 assert 'alert' in parts['alerts'][0]


def test_tripupdate_indexing_skips_unmapped_stops_and_carries_dates():
 if not STOP_IDS:
  STOP_IDS.update(json.loads((Path(__file__).parent.parent / 'output' / 'rail_geo.json').read_text())['stop_ids'])
 mapped_id = next(iter(STOP_IDS))
 entities = [
  {'trip_update': {'trip': {'trip_id': 'T1', 'route_id': 'S-C-201'},
                   'stop_time_update': [
                    {'stop_id': mapped_id, 'departure': {'time': 100}},
                    {'stop_id': 'NOPE', 'departure': {'time': 200}},
                   ]}},
  {'trip_update': {'trip': {'trip_id': 'T2', 'route_id': 'S-C-201',
                            'schedule_relationship': '3',
                            'start_time': '08:00:00', 'start_date': '20261202'},
                   'stop_time_update': [
                    {'stop_id': mapped_id, 'schedule_relationship': 1},
                    {'stop_id': 'NOPE', 'schedule_relationship': 1},
                   ]}},
  {'trip_update': {'trip': {'trip_id': 'T3', 'route_id': 'E-W-201',
                            'schedule_relationship': 3,
                            'start_date': '20261202'}}},
 ]
 updates = index_updates(entities)
 cancellations = index_cancellations(entities)
 assert updates['T1']['code'] == STOP_IDS[mapped_id]
 assert updates['T1']['code'] != 'NOPE'
 assert updates['T1']['route_id'] == 'S-C-201'
 assert cancellations['T2']['cancelled'] is True
 assert cancellations['T3']['cancelled'] is True
 assert cancellations['T2']['skipped'] == [STOP_IDS[mapped_id]]
 assert 'NOPE' not in cancellations['T2']['skipped']
 assert cancellations['T2']['start_time'] == '08:00:00'
 assert cancellations['T2']['start_date'] == '20261202'
 assert cancellations['T3']['start_date'] == '20261202'



def test_unplaceable_events_are_flagged_only_when_they_are_the_evidence():
 import live
 def entity(stop_id, **extra):
  return {'trip_update': {'trip': {'trip_id': 'T'}, 'stop_time_update': {
      'stop_id': stop_id, 'departure': {'time': 100}}, **extra}}
 label = {'vehicle': {'label': 'AMP 701'}}
 saved = dict(STOP_IDS)
 try:
  STOP_IDS.clear()
  assert live.index_updates([entity('sa')]) == {}
  STOP_IDS['sa'] = 'A'
  assert live.index_updates([entity('nope')])['T']['unmatched'] is True
  for extra in ({}, label):
   # The delay is real even when the stop is unknown: the event's, else the trip's.
   late = entity('nope', delay=60, **extra)
   assert live.index_updates([late])['T']['delay'] == 60
   late['trip_update']['stop_time_update'] = [
    {'stop_id': 'x', 'departure': {'time': 200, 'delay': 1800}},
    {'stop_id': 'y', 'departure': {'time': 100, 'delay': 90}}]
   assert live.index_updates([late])['T']['delay'] == 1800
  for extra in ({}, label):
   for pair in ([entity('sa'), entity('nope', **extra)], [entity('nope', **extra), entity('sa')]):
    rec = live.index_updates(pair)['T']
    assert rec['code'] == 'A' and 'unmatched' not in rec, (extra, rec)
 finally:
  STOP_IDS.clear(); STOP_IDS.update(saved)


def test_trip_delay_dedupe_and_cancel():
 with tempfile.TemporaryDirectory() as d:
  a=Archive(Path(d)/'archive.db'); a.open()
  trips={'T2':{'code':'101','t':100,'delay':30,'seq':2,'unit':'AMP 701'}}
  cancelled={'T3':{'cancelled':True,'skipped':[],'route_id':'S-C-201'}}
  assert a.record_tripupdates(trips,cancelled,100)==2
  assert a.record_tripupdates(trips,cancelled,101)==0
  trips['T2']['delay']=45
  assert a.record_tripupdates(trips,cancelled,102)==1
  assert a.c.execute('select count(*) from trip_delay').fetchone()[0]==3
  assert a.c.execute('select cancelled from trip_delay where trip_pk=2').fetchone()[0]==1
  a.close()

def test_archive_rows():
 with tempfile.TemporaryDirectory() as d:
  a=Archive(Path(d)/'archive.db'); a.open()
  e={'vehicle':{'vehicle':'AMP 701','timestamp':95,'trip':{'trip_id':'T1','route_id':'S-C-201'},'position':{'latitude':-36.9,'longitude':174.8,'speed':12.3,'bearing':90}}}
  assert a.record_vehicles([e],100)==1
  assert a.c.execute('select fix_age_s from obs').fetchone()[0]==5
  p={'stop_code':'101','departures':[{'trip_id':'T1','stop_code':'101','stop_seq':1,'scheduledArrivalTime':'2026-12-01T20:19:00Z','scheduledDepartureTime':'2026-12-01T20:20:00+13:00','expectedArrivalTime':'2026-12-01T20:19:30Z','expectedDepartureTime':'2026-12-01T20:20:30+13:00','departureStatus':'on time','arrivalPlatformName':'1','departurePlatformName':'2','monitored':True,'onHold':False,'inCongestion':True}]}
  assert a.record_departures(p,100)==1
  assert a.record_departures(p,101)==0
  p['departures'][0]['expectedDepartureTime']='2026-12-01T20:21:00+13:00'
  assert a.record_departures(p,102)==1
  row=a.c.execute('select sched_arr,sched_dep,exp_arr,exp_dep,plat_arr,plat_dep,monitored,on_hold,in_congestion from stop_event order by stop_event_pk desc limit 1').fetchone()
  assert row[0] and row[1] and row[2] and row[3] and row[4]=='1' and row[5]=='2' and row[6:]==(1,0,1)
  assert a.record_consist('T1',{'response':['AMP 701','AMP 702']})==2
  assert a.c.execute('select consist,partner_pk,c_src from obs').fetchone()[0:]==(2,2,1)
  r=a.c.execute('select seen from stop_event where trip_pk=1 order by stop_event_pk').fetchall(); assert [x[0] for x in r]==[2,1]
  assert a.record_alerts({'now':[{'id':'A','header':'x'}]},100)==1
  a.record_poll('vehicles',100,1,200,5,1); a.record_poll('alerts',101,0,error='failed')
  assert a.c.execute('select count(*) from obs').fetchone()[0]==1
  assert a.c.execute('select count(*) from alert_poll').fetchone()[0]==1
  assert a.c.execute("select ok from poll where source='alerts'").fetchone()[0]==0
  a.close()


if __name__ == '__main__':
 import inspect
 class MonkeyPatch:
  def setattr(self, obj, name, value): setattr(obj, name, value)
  def setenv(self, name, value): os.environ[name] = value
 for name, fn in sorted(globals().items()):
  if name.startswith('test_'):
   fn(MonkeyPatch()) if 'monkeypatch' in inspect.signature(fn).parameters else fn()
 print('all feed archive tests passed')
