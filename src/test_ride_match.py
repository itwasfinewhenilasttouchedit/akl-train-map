#!/usr/bin/env python3
"""Backend ride matcher and account contract checks."""
import os, sqlite3, sys, tempfile, time
from pathlib import Path
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root))
tmp=Path(tempfile.mkdtemp(prefix="ride-match-")); os.environ["FEEDBACK_DB"]=str(tmp/'state.db'); os.environ["FLEET_COOKIE_SECURE"]='0'
import auth
auth.init_db()
uid, session = auth.consume_magic_link(auth.create_magic_link('new@example.test'))
assert auth.user_for_session(session)['username'] is None
assert auth.set_username(uid,'rider') == '@rider'
try: auth.set_username(uid,'hokiFan'); raise AssertionError
except ValueError: pass
# Migration from the old mandatory schema, repeated initialization is safe.
old=tmp/'old.db'; auth.DB_PATH=old
with sqlite3.connect(old) as c:
 c.executescript('CREATE TABLE fleet_user(id INTEGER PRIMARY KEY,email TEXT NOT NULL UNIQUE,username TEXT NOT NULL,username_cf TEXT NOT NULL UNIQUE,created_at INTEGER NOT NULL,verified_at INTEGER NOT NULL); CREATE TABLE fleet_magic_link(token_hash TEXT PRIMARY KEY,email TEXT NOT NULL,username TEXT NOT NULL,expires_at INTEGER NOT NULL,used_at INTEGER); INSERT INTO fleet_user VALUES(1,"x@example.test","@Xman","@xman",1,1);')
auth.init_db(); auth.init_db()
with sqlite3.connect(old) as c: assert c.execute('SELECT username FROM fleet_user WHERE id=1').fetchone()[0]=='@Xman'
# Matcher synthetic train history: 88 km/h for one minute, 2-second phone fixes.
import server
base=time.time()-60
server._POSITION_HISTORY.clear()
for sn in (701,702):
 server._POSITION_HISTORY[sn]=[]
 for i in range(0,61,15):
  server._POSITION_HISTORY[sn].append({'feed_ts':base+i,'lat':-36.85+i*0.00018,'lon':174.76,'speed_kmh':88,'bearing':0,'line':'Western','destination':'Swanson','consist':[701,702]})
samples=[]
for i in range(0,61,2): samples.append({'timestamp':base+i,'lat':-36.85+i*0.00018,'lon':174.76,'accuracy':10,'speed':None,'heading':None})
reason,c=server._match(samples)
assert reason=='ok' and {x['set_no'] for x in c}=={701,702}
assert server._match(samples,702)[0]=='ok'
wrong=list(samples); wrong[10]=dict(wrong[10],lat=-36.9)
assert server._match(wrong,701)[0]=='ok'
station=[dict(x,lat=-36.85,lon=174.76) for x in samples]
assert server._match(station)[0]=='not_moving'
poor=[dict(x,accuracy=100) for x in samples]
assert server._match(poor)[0]=='poor_accuracy'
short=samples[:11]; assert server._match(short)[0]=='too_short'
print('ride matcher checks passed')
