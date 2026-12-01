import tempfile
from pathlib import Path
from archive import Archive

def test_archive_rows():
 with tempfile.TemporaryDirectory(dir='/opt/data/cache') as d:
  a=Archive(Path(d)/'archive.db'); a.open()
  e={'vehicle':{'vehicle':'AMP 701','trip':{'trip_id':'T1','route_id':'S-C-201'},'position':{'latitude':-36.9,'longitude':174.8,'speed':12.3,'bearing':90}}}
  assert a.record_vehicles([e],100)==1
  p={'stop_code':'101','departures':[{'trip_id':'T1','stop_code':'101','stop_seq':1,'scheduledDeparture':100,'expectedDeparture':101,'departureStatus':'on time'}]}
  assert a.record_departures(p,100)==1
  assert a.record_departures(p,101)==0
  p['departures'][0]['expectedDeparture']=130
  assert a.record_departures(p,102)==1
  r=a.c.execute('select seen from stop_event where trip_pk=1 order by stop_event_pk').fetchall(); assert [x[0] for x in r]==[2,1]
  assert a.record_alerts({'now':[{'id':'A','header':'x'}]},100)==1
  a.record_poll('vehicles',100,1,200,5,1); a.record_poll('alerts',101,0,error='failed')
  assert a.c.execute('select count(*) from obs').fetchone()[0]==1
  assert a.c.execute('select count(*) from alert_poll').fetchone()[0]==1
  assert a.c.execute("select ok from poll where source='alerts'").fetchone()[0]==0
  a.close()
