import tempfile
from pathlib import Path
from archive import Archive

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
