from __future__ import annotations
import asyncio, json, logging, os, sqlite3, time
from pathlib import Path
from datetime import datetime, timezone
import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from archive import Archive

DB=Path(os.getenv('FEED_DB','/data/feed.db')); ARCHIVE=Archive(os.getenv('ARCHIVE_DB','/data/archive.db')); LOG=logging.getLogger('akl-feed')
AT='https://api.at.govt.nz'; JP_KEY='693150c317fc42c5a2f871aee3f586af'
SOURCES={'serviceinfo':{'ok':0,'last':0,'errors':0},'vehicles':{'ok':0,'last':0,'errors':0},'tripupdates':{'ok':0,'last':0,'errors':0},'alerts':{'ok':0,'last':0,'errors':0},'consist':{'ok':0,'last':0,'errors':0}}
ACTIVE_INTERVAL_S=20
IDLE_INTERVAL_S=120
REALTIME_STATE={'mode':'active','interval_s':ACTIVE_INTERVAL_S}
REALTIME_SOURCES={'vehicles','tripupdates','alerts'}

# Station parent codes are the public serviceinfo stop codes.
STATIONS=['133','134','125','106','101','100','135','123','102','121','120','115','97','127','113','128','124','107','109','9218','117','98','119','244','144','277','112','605','132','131','146','136','129','105','126','140','114','122','99','108','103','141','606','130','142','143','104','277','9218']

def db():
 c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c

def init():
 DB.parent.mkdir(parents=True,exist_ok=True); ARCHIVE.open(); ARCHIVE.c.execute("INSERT OR IGNORE INTO meta(k,v) VALUES('stop_event_times_from',?)",(str(int(time.time())),)); ARCHIVE.c.commit(); c=db(); c.executescript('''PRAGMA journal_mode=WAL;
 CREATE TABLE IF NOT EXISTS snapshots(source TEXT PRIMARY KEY,fetched_at REAL NOT NULL,ok INTEGER NOT NULL,payload TEXT NOT NULL,error TEXT);
 CREATE TABLE IF NOT EXISTS departures(stop_code TEXT PRIMARY KEY,fetched_at REAL NOT NULL,payload TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS consists(trip_id TEXT PRIMARY KEY,fetched_at REAL NOT NULL,payload TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS poll_log(source TEXT NOT NULL,at REAL NOT NULL,http_status INTEGER,ms INTEGER);
 CREATE INDEX IF NOT EXISTS poll_log_source_at ON poll_log(source,at);'''); c.commit(); c.close()

def secret(name):
 direct=os.getenv(name)
 if direct:return direct.strip()
 u,t=os.getenv('CR_SECRET_URL'),os.getenv('CR_SECRET_TOKEN')
 if not(u and t): return ''
 try:
  r=httpx.get(u.rstrip('/')+'/'+name,headers={'Authorization':'Bearer '+t},timeout=10)
  return (r.json().get('value') or '').strip() if r.status_code==200 else ''
 except Exception: return ''

def save_snapshot(source,payload,ok=True,error=None,status=None,started=None):
 now=time.time(); c=db(); c.execute('INSERT INTO snapshots(source,fetched_at,ok,payload,error) VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET fetched_at=CASE WHEN excluded.ok=1 THEN excluded.fetched_at ELSE snapshots.fetched_at END,ok=excluded.ok,payload=CASE WHEN excluded.ok=1 THEN excluded.payload ELSE snapshots.payload END,error=excluded.error',(source,now,int(ok),json.dumps(payload,separators=(',',':')),error));
 if started is not None:c.execute('INSERT INTO poll_log VALUES(?,?,?,?)',(source,now,status,int((time.monotonic()-started)*1000)))
 c.execute('DELETE FROM poll_log WHERE at<?',(now-7*86400,)); c.commit(); c.close(); SOURCES[source]['errors']=0 if ok else SOURCES[source]['errors']+1; SOURCES[source]['ok']=int(ok); SOURCES[source]['last']=now if ok else SOURCES[source]['last']

def store_departures(code,payload):
 c=db();c.execute('INSERT INTO departures VALUES(?,?,?) ON CONFLICT(stop_code) DO UPDATE SET fetched_at=excluded.fetched_at,payload=excluded.payload',(code,time.time(),json.dumps(payload,separators=(',',':'))));c.commit();c.close()
def store_consist(trip,payload):
 c=db();c.execute('INSERT INTO consists VALUES(?,?,?) ON CONFLICT(trip_id) DO UPDATE SET fetched_at=excluded.fetched_at,payload=excluded.payload',(trip,time.time(),json.dumps(payload,separators=(',',':'))));c.commit();c.close()

async def get_json(client,url,key,source):
 h={'Ocp-Apim-Subscription-Key':key}; started=time.monotonic(); status=None
 for attempt in range(4):
  try:
   r=await client.get(url,headers=h); status=r.status_code; r.raise_for_status(); return r.json(),status,started
  except Exception:
   if attempt==3: raise
   await asyncio.sleep(2**attempt)

async def serviceinfo_pause():
 if REALTIME_STATE['mode']=='active':
  await asyncio.sleep(20)
  return
 deadline=asyncio.get_running_loop().time()+int(os.getenv('FEED_IDLE_INTERVAL_S',IDLE_INTERVAL_S))
 while REALTIME_STATE['mode']=='idle':
  remaining=deadline-asyncio.get_running_loop().time()
  if remaining<=0:return
  await asyncio.sleep(min(5,remaining))

async def serviceinfo_loop():
 key=JP_KEY
 while True:
  for code in STATIONS:
   try:
    async with httpx.AsyncClient(timeout=15) as c:
     body,status,started=await get_json(c,f'{AT}/serviceinfo/v1/departures/{code}',key,'serviceinfo')
    p=(body.get('response') or {}); p['stop_code']=code; store_departures(code,p); ARCHIVE.record_departures(p); ARCHIVE.record_poll('serviceinfo',ok=1,http_status=status,ms=int((time.monotonic()-started)*1000),items=len(ARCHIVE._items(p))); save_snapshot('serviceinfo',{'last_stop':code},True,status=status,started=started)
   except Exception as e: ARCHIVE.record_poll('serviceinfo',ok=0,error=str(e)); save_snapshot('serviceinfo',{'last_stop':code},False,error=str(e)[:180],status=status if 'status' in locals() else None,started=started if 'started' in locals() else None)
   await asyncio.sleep(1.2)
  await serviceinfo_pause()

def split_entities(entities):
    out = {"vehicles": [], "tripupdates": [], "alerts": []}
    for entity in entities:
        if "vehicle" in entity:
            out["vehicles"].append(entity)
        if "trip_update" in entity:
            out["tripupdates"].append(entity)
        if "alert" in entity:
            out["alerts"].append(entity)
    return out


def _snapshot_payload(source):
    c = db(); row = c.execute("SELECT payload FROM snapshots WHERE source=?", (source,)).fetchone(); c.close()
    return json.loads(row[0]) if row else {}


def rail_vehicle_entities(entities):
    """Keep rail stock plus ferries on active ferry trips for downstream apps.

    The name remains for compatibility with the feed's rail scheduling logic;
    ferries are explicitly route-based (never inferred from a vessel label).
    """
    from live import RAIL_ROUTE_IDS, RAIL_UNIT_PREFIXES, vehicle_label
    ferry_route_ids = {"BAYS-240", "BIRK-240", "DEV-209", "GULF-209", "HCRU-209",
                       "HMB-209", "HOBS-209", "KPHM-495", "KPHS-495", "MTAR-209",
                       "MTIA-209", "MTID-241", "PINE-210", "RAK-211", "RANG-209",
                       "TIRI-240", "WSTH-211"}
    kept = []
    for e in entities:
        v = e.get("vehicle") or {}; trip = v.get("trip") or {}
        route = str(trip.get("route_id") or "")
        label = vehicle_label(e) or ""
        if (route in RAIL_ROUTE_IDS or route in ferry_route_ids
                or label.upper().startswith(RAIL_UNIT_PREFIXES)):
            kept.append(e)
    return kept


def process_vehicles(entities):
    rail = rail_vehicle_entities(entities)
    save_snapshot("vehicles", {"vehicles": rail, "count": len(rail), "fetched_at": time.time()}, True)
    ARCHIVE.record_vehicles(rail)
    return rail


def next_interval(rail_vehicles, rail_trips):
    active_vehicles = sum(bool(((e.get("vehicle") or {}).get("trip") or {}).get("trip_id")) for e in rail_vehicles)
    active_trips = len(rail_trips) if hasattr(rail_trips, "__len__") else sum(1 for _ in rail_trips)
    active = active_vehicles + active_trips > 0
    active_s = int(os.getenv("FEED_ACTIVE_INTERVAL_S", ACTIVE_INTERVAL_S))
    idle_s = int(os.getenv("FEED_IDLE_INTERVAL_S", IDLE_INTERVAL_S))
    return active_s if active else idle_s


def process_tripupdates(entities):
    from live import index_updates, index_cancellations, RAIL_ROUTE_IDS, RAIL_UNIT_PREFIXES
    raw_updates = index_updates(entities); cancelled = index_cancellations(entities)
    raw_updates = {tid: item for tid, item in raw_updates.items() if item.get("route_id") in RAIL_ROUTE_IDS or str(item.get("unit") or "").upper().startswith(RAIL_UNIT_PREFIXES)}
    cancelled = {tid: item for tid, item in cancelled.items() if item.get("route_id") in RAIL_ROUTE_IDS or str(item.get("unit") or "").upper().startswith(RAIL_UNIT_PREFIXES)}
    updates = {tid: {**{k: item.get(k) for k in ("code", "t", "delay", "seq", "unit")},
                     # Service-date evidence, only where AT sent it.
                     **{k: item[k] for k in ("start_date", "schedule_relationship", "unmatched") if k in item}}
               for tid, item in raw_updates.items()}
    payload = {"trips": updates, "cancelled": cancelled, "count": len(updates), "fetched_at": time.time()}
    save_snapshot("tripupdates", payload, True)
    ARCHIVE.record_tripupdates(updates, cancelled)
    return updates


async def process_alerts(entities):
    from alerts import fetch
    from live import RAIL_ROUTE_IDS, STOP_IDS, station
    payload = await fetch("", RAIL_ROUTE_IDS, set(STOP_IDS), STOP_IDS, station, entities=entities)
    save_snapshot("alerts", payload, True)
    ARCHIVE.record_alerts(payload)


def set_realtime_mode(interval_s):
    mode = "idle" if interval_s != int(os.getenv("FEED_ACTIVE_INTERVAL_S", ACTIVE_INTERVAL_S)) else "active"
    if mode != REALTIME_STATE["mode"]:
        LOG.info("realtime poll mode: %s -> %s (interval_s=%s)", REALTIME_STATE["mode"], mode, interval_s)
    REALTIME_STATE.update(mode=mode, interval_s=interval_s)


async def realtime_loop():
    last_alerts = 0.0
    while True:
        started = time.monotonic(); status = None
        try:
            key = secret("AT_API_KEY")
            if not key:
                raise RuntimeError("AT_API_KEY unavailable")
            async with httpx.AsyncClient(timeout=25) as client:
                body, status, _ = await get_json(client, "https://api.at.govt.nz/realtime/legacy", key, "realtime")
            entities = ((body.get("response") or {}).get("entity") or [])
            parts = split_entities(entities)
            rail_vehicles = process_vehicles(parts["vehicles"])
            rail_trips = process_tripupdates(parts["tripupdates"])
            now = time.monotonic()
            if now - last_alerts >= 300 or not _snapshot_payload("alerts"):
                await process_alerts(parts["alerts"]); last_alerts = now
            else:
                save_snapshot("alerts", _snapshot_payload("alerts"), True)
            ARCHIVE.record_poll("realtime", ok=1, http_status=status, ms=int((time.monotonic()-started)*1000), items=len(entities))
            interval_s = next_interval(rail_vehicles, rail_trips)
            set_realtime_mode(interval_s)
        except Exception as e:
            set_realtime_mode(int(os.getenv("FEED_ACTIVE_INTERVAL_S", ACTIVE_INTERVAL_S)))
            for source in ("vehicles", "tripupdates", "alerts"):
                save_snapshot(source, {}, False, error=str(e)[:180])
            ARCHIVE.record_poll("realtime", ok=0, http_status=status, ms=int((time.monotonic()-started)*1000), items=0, error=str(e))
        await asyncio.sleep(REALTIME_STATE["interval_s"])


async def consist_loop():
 # Let the first vehicle snapshot arrive before selecting active trips.
 await asyncio.sleep(45)
 # Refresh consist for active trips only, using serviceinfo's public key.
 while True:
  try:
   c=db(); row=c.execute("SELECT payload FROM snapshots WHERE source='vehicles'").fetchone(); c.close(); trips=[]
   for e in (json.loads(row['payload']).get('vehicles',[]) if row else []):
    t=(e.get('vehicle') or {}).get('trip') or {}; tid=t.get('trip_id')
    if tid: trips.append(tid)
   async with httpx.AsyncClient(timeout=12) as cl:
    for tid in dict.fromkeys(trips):
     try:
      started=time.monotonic(); body,_,_=await get_json(cl,f'{AT}/serviceinfo/v1/vehicles/byTripId/{tid}',JP_KEY,'consist'); store_consist(tid,body); items=ARCHIVE.record_consist(tid,body); save_snapshot('consist',{'trip_id':tid},True,status=200,started=started); ARCHIVE.record_poll('consist',ok=1,http_status=200,ms=int((time.monotonic()-started)*1000),items=items)
     except Exception as e: save_snapshot('consist',{'trip_id':tid},False,error=str(e)[:180],started=started if 'started' in locals() else None); ARCHIVE.record_poll('consist',ok=0,error=str(e))
  except Exception as e: LOG.warning('consist: %s',e)
  await asyncio.sleep(600)

app=FastAPI()
def auth(x):
 tok=secret('AKL_FEED_TOKEN')
 if not tok or x != 'Bearer '+tok: raise HTTPException(401,'unauthorized')
def wrap(source, payload, fetched):
 age=max(0,time.time()-fetched); threshold=3*REALTIME_STATE["interval_s"] if source in REALTIME_SOURCES else 120
 return {'source':source,'fetched_at':datetime.fromtimestamp(fetched,timezone.utc).isoformat(),'age_s':round(age,1),'stale':age>threshold,'data':payload}
def snap(source):
 c=db();r=c.execute('SELECT * FROM snapshots WHERE source=?',(source,)).fetchone();c.close();return wrap(source,json.loads(r['payload']) if r else {},r['fetched_at'] if r else 0)
@app.get('/health')
def health():
 c=db(); rows=c.execute('SELECT source,fetched_at,ok,error FROM snapshots').fetchall();c.close(); now=time.time()
 sources={}
 for r in rows:
  age=round(now-r['fetched_at'],1) if r['fetched_at'] else None
  entry={'last_ok':r['fetched_at'] if r['ok'] else None,'age_s':age,'error_count':SOURCES.get(r['source'],{}).get('errors',0),'error':r['error']}
  if r['source'] in REALTIME_SOURCES:
   entry.update(mode=REALTIME_STATE['mode'],interval_s=REALTIME_STATE['interval_s'],stale=age is None or age>3*REALTIME_STATE['interval_s'])
  sources[r['source']]=entry
 return {'ok':all(r['ok'] for r in rows) if rows else False,'realtime_mode':dict(REALTIME_STATE),'sources':sources}
@app.get('/v1/vehicles')
def vehicles(authorization: str|None = Header(default=None)):
 auth(authorization);return snap('vehicles')
@app.get('/v1/alerts')
def alert_api(authorization: str|None = Header(default=None)):
 auth(authorization);return snap('alerts')
@app.get('/v1/tripupdates')
def tripupdates(authorization: str|None = Header(default=None)):
 auth(authorization);return snap('tripupdates')
@app.get('/v1/departures/{stop_code}')
def dep(stop_code:str,authorization: str|None = Header(default=None)):
 auth(authorization);c=db();r=c.execute('SELECT fetched_at,payload FROM departures WHERE stop_code=?',(stop_code,)).fetchone();c.close();return wrap('serviceinfo',json.loads(r['payload']) if r else {},r['fetched_at'] if r else 0)
@app.get('/v1/departures')
def deps(authorization: str|None = Header(default=None)):
 auth(authorization);c=db();rs=c.execute('SELECT stop_code,fetched_at,payload FROM departures').fetchall();c.close();return {'source':'serviceinfo','fetched_at':datetime.now(timezone.utc).isoformat(),'age_s':0,'stale':False,'data':{r['stop_code']:wrap('serviceinfo',json.loads(r['payload']),r['fetched_at']) for r in rs}}
@app.get('/v1/consist/{trip_id}')
def consist(trip_id:str,authorization: str|None = Header(default=None)):
 auth(authorization);c=db();r=c.execute('SELECT fetched_at,payload FROM consists WHERE trip_id=?',(trip_id,)).fetchone();c.close();return wrap('serviceinfo',json.loads(r['payload']) if r else {},r['fetched_at'] if r else 0)
@app.get('/v1/snapshot')
def snapshot(authorization: str|None = Header(default=None)):
 auth(authorization);return {'vehicles':snap('vehicles'),'tripupdates':snap('tripupdates'),'alerts':snap('alerts'),'departures':deps(authorization),'serviceinfo':snap('serviceinfo')}
@app.get('/v1/archive/stats')
def archive_stats(authorization: str|None = Header(default=None)):
 auth(authorization); c=ARCHIVE.c; out={}
 for t in ('unit','trip','place','obs','stop_event','trip_delay','poll','alert','alert_poll'): out[t]={'rows':c.execute('SELECT count(*) FROM '+t).fetchone()[0]}
 try: out['_dbstat']={r['name']:r['bytes'] for r in c.execute("SELECT name,sum(pgsize) bytes FROM dbstat GROUP BY name")}
 except sqlite3.OperationalError: out['_dbstat']=None
 page=c.execute('PRAGMA page_count').fetchone()[0]*c.execute('PRAGMA page_size').fetchone()[0]; free=c.execute('PRAGMA freelist_count').fetchone()[0]*c.execute('PRAGMA page_size').fetchone()[0]; out['_pages']={'page_count_bytes':page,'freelist_bytes':free,'used_bytes':page-free}; return out
@app.get('/v1/archive/history/{unit}')
def archive_history(unit:str,limit:int=100,authorization: str|None = Header(default=None)):
 auth(authorization); c=ARCHIVE.c; return [dict(r) for r in c.execute('SELECT o.* FROM obs o JOIN unit u USING(unit_pk) WHERE u.unit=? ORDER BY ts DESC LIMIT ?',(unit,min(limit,1000)))]
@app.get('/v1/archive/stop/{stop_code}')
def archive_stop(stop_code:str,since:int=0,authorization: str|None = Header(default=None)):
 auth(authorization); return [dict(r) for r in ARCHIVE.c.execute('SELECT * FROM stop_event WHERE stop_code=? AND last_seen>=? ORDER BY last_seen',(stop_code,since))]
@app.on_event('startup')
async def startup():
 init(); app.state.tasks=[asyncio.create_task(x()) for x in (serviceinfo_loop,realtime_loop,consist_loop)]
