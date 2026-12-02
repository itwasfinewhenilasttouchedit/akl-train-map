from __future__ import annotations
import hashlib,json,os,sqlite3,time
from datetime import datetime
from pathlib import Path

SRC={'at':1,'inferred':2,'latched':3,'gps':4,'schedule':5}; F_IN_SERVICE=1
OBS_COLS='ts,unit_pk,trip_pk,lat,lon,bearing,speed_dkmh,delay_s,progress,fix_age_s,flags,consist,partner_pk,pos,c_src,o_src,occ,from_pk,to_pk,plat,eta_s,near_pk,near_m,skipped'
class Archive:
 def __init__(self,path=None): self.path=Path(path or os.getenv('ARCHIVE_DB','/data/archive.db')); self.c=None; self.units={}; self.trips={}; self.places={}; self.consists={}
 def open(self):
  self.path.parent.mkdir(parents=True,exist_ok=True); self.c=sqlite3.connect(self.path,check_same_thread=False); self.c.row_factory=sqlite3.Row; self.c.execute('PRAGMA journal_mode=WAL'); self.c.execute('PRAGMA synchronous=NORMAL')
  self.c.executescript('''CREATE TABLE IF NOT EXISTS unit(unit_pk INTEGER PRIMARY KEY,unit TEXT UNIQUE NOT NULL); CREATE TABLE IF NOT EXISTS trip(trip_pk INTEGER PRIMARY KEY,trip_id TEXT UNIQUE NOT NULL,route TEXT,origin TEXT,terminus TEXT,dest TEXT); CREATE TABLE IF NOT EXISTS place(place_pk INTEGER PRIMARY KEY,name TEXT UNIQUE NOT NULL); CREATE TABLE IF NOT EXISTS obs(ts INTEGER NOT NULL,unit_pk INTEGER NOT NULL,trip_pk INTEGER,lat REAL,lon REAL,bearing INTEGER,speed_dkmh INTEGER,delay_s INTEGER,progress REAL,fix_age_s INTEGER,flags INTEGER NOT NULL DEFAULT 0,consist INTEGER,partner_pk INTEGER,pos INTEGER,c_src INTEGER,o_src INTEGER,occ INTEGER,from_pk INTEGER,to_pk INTEGER,plat TEXT,eta_s INTEGER,near_pk INTEGER,near_m INTEGER,skipped TEXT,PRIMARY KEY(unit_pk,ts)) WITHOUT ROWID; CREATE TABLE IF NOT EXISTS stop_event(stop_event_pk INTEGER PRIMARY KEY,trip_pk INTEGER,stop_code TEXT,stop_seq INTEGER,sched_arr INTEGER,sched_dep INTEGER,exp_arr INTEGER,exp_dep INTEGER,plat_arr TEXT,plat_dep TEXT,status TEXT,monitored INTEGER,on_hold INTEGER,in_congestion INTEGER,first_seen INTEGER,last_seen INTEGER,seen INTEGER,rev TEXT,UNIQUE(trip_pk,stop_code,stop_seq,rev)); CREATE INDEX IF NOT EXISTS stop_code_dep ON stop_event(stop_code,sched_dep); CREATE INDEX IF NOT EXISTS stop_last ON stop_event(last_seen); CREATE TABLE IF NOT EXISTS poll(source TEXT NOT NULL,ts INTEGER NOT NULL,ok INTEGER NOT NULL,http_status INTEGER,ms INTEGER,items INTEGER,error TEXT,PRIMARY KEY(source,ts)); CREATE TABLE IF NOT EXISTS alert(alert_pk INTEGER PRIMARY KEY,alert_id TEXT NOT NULL,rev TEXT NOT NULL,bucket TEXT,header TEXT,description TEXT,effect TEXT,effect_detail TEXT,cause TEXT,severity TEXT,routes TEXT,stations TEXT,starts INTEGER,ends INTEGER,first_seen INTEGER NOT NULL,last_seen INTEGER NOT NULL,seen INTEGER NOT NULL DEFAULT 1,UNIQUE(alert_id,rev)); CREATE TABLE IF NOT EXISTS alert_poll(ts INTEGER PRIMARY KEY,ok INTEGER NOT NULL,total_feed INTEGER,rail_now INTEGER,rail_soon INTEGER,error TEXT); CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT); INSERT OR IGNORE INTO meta VALUES('schema_version','1');'''); self.c.commit()
  self.c.execute('CREATE TABLE IF NOT EXISTS trip_delay(ts INTEGER NOT NULL,trip_pk INTEGER NOT NULL,stop_code TEXT,delay_s INTEGER,seq INTEGER,cancelled INTEGER NOT NULL DEFAULT 0)')
  self.c.execute('CREATE INDEX IF NOT EXISTS trip_delay_lookup ON trip_delay(trip_pk,stop_code,ts)')
  self.c.commit()
  for t,d,col in [('unit',self.units,'unit'),('trip',self.trips,'trip_id'),('place',self.places,'name')]:
   for r in self.c.execute(f'SELECT {t}_pk,{col} FROM {t}'): d[r[1]]=r[0]
 def close(self):
  if self.c:self.c.close();self.c=None
 def _dim(self,cache,table,col,val):
  if not val:return None
  key=str(val)
  if key in cache:return cache[key]
  cur=self.c.execute(f'INSERT OR IGNORE INTO {table}({col}) VALUES(?)',(key,)); pk=cur.lastrowid or self.c.execute(f'SELECT {table}_pk FROM {table} WHERE {col}=?',(key,)).fetchone()[0]; cache[key]=pk; return pk
 def _unit(self,v): return self._dim(self.units,'unit','unit',v)
 def _trip(self,t):
  tid=t.get('trip_id') or t.get('trip')
  if not tid:return None
  if tid in self.trips:return self.trips[tid]
  cur=self.c.execute('INSERT OR IGNORE INTO trip(trip_id,route,origin,terminus,dest) VALUES(?,?,?,?,?)',(tid,t.get('route_id') or t.get('route'),t.get('origin'),t.get('terminus'),t.get('dest'))); pk=cur.lastrowid or self.c.execute('SELECT trip_pk FROM trip WHERE trip_id=?',(tid,)).fetchone()[0]; self.trips[tid]=pk; return pk
 @staticmethod
 def _epoch(v):
  if v is None or v=='': return None
  if isinstance(v,(int,float)): return int(v)
  try:return int(float(str(v)))
  except (TypeError,ValueError):
   try:return int(datetime.fromisoformat(str(v).replace('Z','+00:00')).timestamp())
   except (TypeError,ValueError):return None
 def record_poll(self,source,ts=None,ok=1,http_status=None,ms=None,items=None,error=None):
  try:self.c.execute('INSERT OR REPLACE INTO poll VALUES(?,?,?,?,?,?,?)',(source,int(ts or time.time()),int(ok),http_status,ms,items,str(error)[:500] if error else None));self.c.commit()
  except Exception:self.c.rollback()
 def record_vehicles(self,entities,ts=None):
  try:
   now=float(ts or time.time()); rows=[]
   for e in entities:
    v=e.get('vehicle') or {}; tr=v.get('trip') or {}; vd=v.get('vehicle') or {}; unit=(vd.get('label') or vd.get('id')) if isinstance(vd,dict) else vd; unit=unit or v.get('vehicle_descriptor') or v.get('label')
    if not unit:continue
    pos=v.get('position') or {}; tid=tr.get('trip_id'); info=self.consists.get(tid); consist=partner=c_src=None
    if info: consist=info['count']; partner=self._unit(info['partner_by_unit'].get(' '.join(str(unit).split()))); c_src=1
    def n(x,s=1):
     try:return int(round(float(x)*s))
     except (TypeError,ValueError):return None
    try:age=max(0,int(round(now-float(v.get('timestamp'))))) if v.get('timestamp') is not None else None
    except (TypeError,ValueError):age=None
    rows.append((int(now),self._unit(unit),self._trip({'trip_id':tid,'route':tr.get('route_id')}),pos.get('latitude'),pos.get('longitude'),n(pos.get('bearing')),n(pos.get('speed'),10),None,None,age,F_IN_SERVICE if tid else 0,consist,partner,None,c_src,None,v.get('occupancy_status'),None,None,None,None,None,None,None))
   self.c.executemany(f'INSERT OR REPLACE INTO obs({OBS_COLS}) VALUES('+','.join('?'*24)+')',rows);self.c.commit();return len(rows)
  except Exception:self.c.rollback();return 0
 def record_consist(self,trip_id,payload):
  response=payload.get('response') if isinstance(payload,dict) else payload
  if not isinstance(response,list):return 0
  units=[]
  for x in response:
   if isinstance(x,dict):x=x.get('label') or x.get('id') or x.get('unit')
   if x:units.append(' '.join(str(x).split()))
  units=list(dict.fromkeys(units)); self.consists[trip_id]={'count':len(units),'partner_by_unit':{u:next((x for x in units if x!=u),None) for u in units}}; tpk=self.trips.get(trip_id) or self._trip({'trip_id':trip_id})
  for u in units:self._unit(u)
  for u in units:self.c.execute('UPDATE obs SET consist=?,partner_pk=?,c_src=1 WHERE trip_pk=? AND unit_pk=?',(len(units),self._unit(self.consists[trip_id]['partner_by_unit'][u]),tpk,self._unit(u)))
  self.c.commit();return len(units)
 def record_tripupdates(self,trips,cancelled,ts=None):
  now=int(ts or time.time()); written=0
  try:
   for tid,item in (trips or {}).items():
    if not isinstance(item,dict):continue
    tpk=self._trip({'trip_id':tid})
    code=item.get('code'); delay=item.get('delay'); delay=int(delay) if delay is not None else None; seq=item.get('seq')
    old=self.c.execute('SELECT delay_s,cancelled FROM trip_delay WHERE trip_pk=? AND stop_code IS ? ORDER BY ts DESC LIMIT 1',(tpk,code)).fetchone()
    if not old or old['delay_s'] != delay or old['cancelled'] != 0:
     self.c.execute('INSERT INTO trip_delay VALUES(?,?,?,?,?,0)',(now,tpk,code,delay,seq)); written+=1
   for tid,item in (cancelled or {}).items():
    if not isinstance(item,dict):continue
    tpk=self._trip({'trip_id':tid}); skipped=item.get('skipped') or []
    codes=skipped or [None]
    for code in codes:
     old=self.c.execute('SELECT delay_s,cancelled FROM trip_delay WHERE trip_pk=? AND stop_code IS ? ORDER BY ts DESC LIMIT 1',(tpk,code)).fetchone()
     if not old or old['delay_s'] is not None or old['cancelled'] != 1:
      self.c.execute('INSERT INTO trip_delay VALUES(?,?,?,?,?,1)',(now,tpk,code,None,item.get('seq'))); written+=1
   self.c.commit(); return written
  except Exception:
   self.c.rollback(); return 0
 def _rev(self,x):return hashlib.sha1(json.dumps(x,sort_keys=True,default=str).encode()).hexdigest()[:12]
 def _items(self,p):
  if isinstance(p,dict):
   for k in ('departures','departure','movements','results','items','stopEvents','serviceJourney'):
    if isinstance(p.get(k),list):return p[k]
   for v in p.values():
    r=self._items(v)
    if r:return r
  return p if isinstance(p,list) else []
 def record_departures(self,payload,ts=None):
  now=int(ts or time.time());new=0
  try:
   for x in self._items(payload):
    if not isinstance(x,dict):continue
    trip=x.get('trip_id') or x.get('tripId') or x.get('vehicleJourneyName') or (x.get('trip') or {}).get('tripId'); code=x.get('stop_code') or x.get('stopCode') or x.get('stop_id') or (payload.get('stop_code') if isinstance(payload,dict) else None)
    if not trip or not code:continue
    self._dim(self.places,'place','name',code)
    def g(*ks):
     for k in ks:
      if k in x:return x[k]
     return None
    vals=[self.trips.get(trip) or self._trip({'trip_id':trip}),str(code),g('stop_seq','stopSequence','sequence'),self._epoch(g('sched_arr','scheduledArrival','scheduledArrivalTime','scheduled_arrival')),self._epoch(g('sched_dep','scheduledDeparture','scheduledDepartureTime','scheduled_departure')),self._epoch(g('exp_arr','expectedArrival','expectedArrivalTime','expected_arrival')),self._epoch(g('exp_dep','expectedDeparture','expectedDepartureTime','expected_departure')),g('plat_arr','arrivalPlatform','arrivalPlatformName'),g('plat_dep','departurePlatform','departurePlatformName'),g('status','arrivalStatus','departureStatus'),int(bool(g('monitored'))),int(bool(g('on_hold','onHold'))),int(bool(g('in_congestion','inCongestion')))]
    rev=self._rev(vals[1:]);old=self.c.execute('SELECT stop_event_pk,rev FROM stop_event WHERE trip_pk=? AND stop_code=? AND stop_seq=? ORDER BY last_seen DESC LIMIT 1',(vals[0],vals[1],vals[2])).fetchone()
    if old and old['rev']==rev:self.c.execute('UPDATE stop_event SET last_seen=?,seen=seen+1 WHERE stop_event_pk=?',(now,old['stop_event_pk']))
    else:self.c.execute('INSERT INTO stop_event(trip_pk,stop_code,stop_seq,sched_arr,sched_dep,exp_arr,exp_dep,plat_arr,plat_dep,status,monitored,on_hold,in_congestion,first_seen,last_seen,seen,rev) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(*vals,now,now,1,rev));new+=1
   self.c.commit();return new
  except Exception:self.c.rollback();return 0
 def record_alerts(self,p,ts=None):
  now=int(ts or time.time());new=0
  try:
   for bucket in ('now','upcoming'):
    for a in p.get(bucket,[]):
     aid=str(a.get('id') or '');rev=self._rev({k:a.get(k) for k in ('header','description','effect','effect_detail','cause','severity','routes','stations','starts','ends')})
     if not aid:continue
     q=self.c.execute('UPDATE alert SET last_seen=?,seen=seen+1,bucket=? WHERE alert_id=? AND rev=?',(now,bucket,aid,rev))
     if not q.rowcount:self.c.execute('INSERT OR IGNORE INTO alert(alert_id,rev,bucket,header,description,effect,effect_detail,cause,severity,routes,stations,starts,ends,first_seen,last_seen,seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(aid,rev,bucket,a.get('header'),a.get('description'),a.get('effect'),a.get('effect_detail'),a.get('cause'),a.get('severity'),','.join(a.get('routes') or []),','.join(a.get('stations') or []),a.get('starts'),a.get('ends'),now,now,1));new+=1
   self.c.execute('INSERT OR REPLACE INTO alert_poll VALUES(?,?,?,?,?,?)',(now,0 if p.get('error') else 1,p.get('total_feed'),len(p.get('now',[])),len(p.get('upcoming',[])),p.get('error')));self.c.commit();return new
  except Exception:self.c.rollback();return 0
