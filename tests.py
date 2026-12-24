"""Run against a disposable database only. Test data are fictional."""
import os,tempfile,sys,time,re,io,urllib.parse,zipfile,json,base64,threading
from pathlib import Path
from http.cookies import SimpleCookie
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults
os.environ['MGSA_TEST_MODE']='1'
from config import load_env

load_env()

PG='--postgres-test' in sys.argv
if not PG or not re.fullmatch(r'mgsa_test_[a-f0-9]{12}',os.environ.get('MGSA_DB','')):
   raise SystemExit('Run tests with --postgres-test against a disposable mgsa_test_<12 hex> database')
keydir=tempfile.TemporaryDirectory();keypath=Path(keydir.name)/'key';keypath.write_text(os.urandom(32).hex());os.environ['MGSA_LOGIN_SECRET_FILE']=str(keypath)
os.environ['MGSA_USERS_DIR']=str(Path(keydir.name)/'users')
os.environ['MGSA_EVENTS_DIR']=str(Path(keydir.name)/'events')
from app import application,LOCALES,today,dashboard,TEMPLATES
from db import init_db,database,uid,ready
from security import password_hash,LOGIN_COOKIE,LOGIN_TTL,issue_login_cookie,read_login_cookie
init_db();assert ready()
with database() as d:
   device_columns={row['column_name']:row for row in d.all(
       "SELECT column_name,is_nullable FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='devices'"
   )}
   detail_columns={row['column_name']:row for row in d.all(
       "SELECT column_name,is_nullable,column_default FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='device_details'"
   )}
   people_columns={row['column_name']:row for row in d.all(
       "SELECT column_name,data_type,is_nullable FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='people'"
   )}
   event_columns={row['column_name']:row for row in d.all(
       "SELECT column_name,is_nullable FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='events'"
   )}
   tables={row['table_name'] for row in d.all(
       "SELECT table_name FROM information_schema.tables "
       "WHERE table_schema=current_schema() AND table_type='BASE TABLE'"
   )}
   assert set(device_columns)=={'id','label','model','note','updated_at'}
   assert set(detail_columns)=={
       'device_id','manufacturer','serial','location','ip','port','position','username','password'
   }
   assert detail_columns['username']['is_nullable']=='YES'
   assert detail_columns['password']['is_nullable']=='YES'
   assert people_columns['photo_path']['is_nullable']=='YES'
   assert people_columns['photo']['data_type']=='bytea'
   assert event_columns['person_id']['is_nullable']=='YES'
   assert d.one("SELECT id FROM people WHERE reference='__unknown__'") is None
   event_meta_columns={row['column_name']:row for row in d.all(
       "SELECT column_name,is_nullable FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='event_meta'"
   )}
   assert event_meta_columns['snapshot_path']['is_nullable']=='YES'
   assert event_meta_columns['temperature']['is_nullable']=='YES'
   assert 'device_checks' not in tables
   assert {'schema_version','users','sessions','login_attempts','people','permits',
           'events','devices','device_details','event_meta','audit','door_open_suppressions'} <= tables
   suppression_columns={row['column_name'] for row in d.all(
       "SELECT column_name FROM information_schema.columns "
       "WHERE table_schema=current_schema() AND table_name='door_open_suppressions'"
   )}
   assert suppression_columns=={'ip','port','event_id','expires_at'}
   constraints=d.all(
       "SELECT check_clause FROM information_schema.check_constraints "
       "WHERE constraint_schema=current_schema()"
   )
   assert any('denied' in row['check_clause'] for row in constraints)
try:
   with database() as d:
       d.write('INSERT INTO devices (id,label,model,note,updated_at) VALUES (?,?,?,?,?)',
               (uid(),'Invalid position','test','',int(time.time())))
       d.write('INSERT INTO device_details (device_id,position) VALUES (?,?)',
               (d.one("SELECT id FROM devices WHERE label='Invalid position'")['id'],2))
except Exception as exc:
   import psycopg2
   if not isinstance(exc, psycopg2.errors.CheckViolation):
       raise
else:
   raise AssertionError('device_details.position accepted an unsupported value')
init_db();init_db();assert ready()
print('PASS: PostgreSQL schema, CHECK constraints and idempotent initialization.')
assert set(LOCALES['ru'])==set(LOCALES['uz-Latn-x-new']);assert all(ch in ''.join(LOCALES['uz-Latn-x-new'].values()) for ch in 'öğşç')
for name in TEMPLATES.list_templates():TEMPLATES.get_template(name)
with database() as d:
    assert d.one('SELECT COUNT(*) AS n FROM users')['n']==0
    admin=uid();d.write('INSERT INTO users VALUES (?,?,?,?,?,?)',(admin,'test_admin',password_hash('Test-only_2026-long!'),'admin',1,int(time.time())))
class Client:
    def __init__(self):self.jar={};self.csrf='';self.status=0;self.headers={};self.request_headers={};self.response_headers=[]
    def req(self,path,method='GET',data=None):
        env={};setup_testing_defaults(env);uri=urllib.parse.urlsplit(path);env.update({'REQUEST_METHOD':method,'PATH_INFO':uri.path,'QUERY_STRING':uri.query,'HTTP_HOST':'localhost','REMOTE_ADDR':'127.0.0.2','HTTP_COOKIE':'; '.join(f'{k}={v}' for k,v in self.jar.items()),'wsgi.url_scheme':'https'});env.update(self.request_headers)
        if data is not None:
            raw=urllib.parse.urlencode(data).encode();env.update({'CONTENT_TYPE':'application/x-www-form-urlencoded','CONTENT_LENGTH':str(len(raw)),'wsgi.input':io.BytesIO(raw)})
        def start(status,headers):
            self.status=int(status.split()[0]);self.headers=dict(headers);self.response_headers=headers
            for k,v in headers:
                if k.lower()=='set-cookie':
                    c=SimpleCookie();c.load(v)
                    for a,m in c.items():
                        if m['max-age']=='0':self.jar.pop(a,None)
                        else:self.jar[a]=m.value
        body=b''.join(application(env,start))
        if 'text/html' in self.headers.get('Content-Type',''):
            m=re.search(r'name="csrf" value="([A-Za-z0-9_-]+)"',body.decode());
            if m:self.csrf=m.group(1)
        return body
    def get(self,path,expected=200):
        b=self.req(path);assert self.status==expected,(path,self.status,b[:400]);return b
    def post(self,path,data,expected=303,csrf=True):
        b=self.req(path,'POST',{'csrf':self.csrf if csrf else 'invalid',**data});assert self.status==expected,(path,self.status,b[:400]);return b
    def login(self,name,pw):
        self.open_login();self.post('/login',{'username':name,'password':pw});self.get('/')
    def open_login(self):
        body=self.req('/login')
        if self.status==303:body=self.get(self.headers['Location'])
        else:assert self.status==200,(self.status,body[:400])
        return body
# First connection cookie handshake, stable multi-tab login, cookie rejection, expiry and tampering.
c0=Client();c0.get('/login?init=1',409);assert 'Браузер не сохранил cookie'.encode() in c0.req('/login?init=1');assert b'data-login-form' not in c0.req('/login?init=1')
c0.get('/login',303);flags=[v for k,v in c0.response_headers if k=='Set-Cookie' and v.startswith(LOGIN_COOKIE+'=')][0];assert 'Secure' in flags and 'HttpOnly' in flags and 'SameSite=Strict' in flags and 'Path=/' in flags and 'Domain=' not in flags
c0.get('/login?init=1');assert c0.headers['Referrer-Policy']=='same-origin';first=c0.csrf;cookie=c0.jar[LOGIN_COOKIE];c0.get('/login');assert first==c0.csrf and cookie==c0.jar[LOGIN_COOKIE];c0.get('/login/token');assert json.loads(c0.req('/login/token'))['csrf']==first
# Invalid CSRF and cross-origin forms never create sessions or consume login attempts.
c0.post('/login',{'username':'test_admin','password':'Test-only_2026-long!'},403,csrf=False);assert 'Форма входа обновлена'.encode() in c0.req('/login','POST',{'csrf':'invalid','username':'test_admin','password':'Test-only_2026-long!'})
for headers in ({'HTTP_ORIGIN':'https://wrong.invalid'},{'HTTP_ORIGIN':'null'},{'HTTP_ORIGIN':'https://localhost','HTTP_SEC_FETCH_SITE':'cross-site'}):
    c0.request_headers=headers;c0.post('/login',{'username':'test_admin','password':'Test-only_2026-long!'},403)
c0.request_headers={}
with database() as d:assert d.one('SELECT COUNT(*) AS n FROM sessions')['n']==0 and d.one('SELECT COUNT(*) AS n FROM login_attempts')['n']==0
# Half-life renewal keeps the browser nonce and form token stable, expiry renews safely.
state=read_login_cookie(cookie);c0.jar[LOGIN_COOKIE]=issue_login_cookie(state['nonce'],int(time.time())-LOGIN_TTL//2-1);rot=json.loads(c0.get('/login/token'));assert rot['status']=='renewed' and rot['csrf']==first;assert json.loads(c0.get('/login/token?verify=1'))['csrf']==first
c0.jar[LOGIN_COOKIE]=issue_login_cookie(state['nonce'],int(time.time())-LOGIN_TTL-2);c0.post('/login',{'username':'test_admin','password':'Test-only_2026-long!'},303);assert c0.headers['Location']=='/login?retry=1'
c0.jar[LOGIN_COOKIE]=cookie[:-1]+('1' if cookie[-1]!='1' else '2');c0.get('/login/token?verify=1',409);renewed=json.loads(c0.get('/login/token'));assert renewed['status']=='renewed' and renewed['csrf']!=first;assert json.loads(c0.get('/login/token?verify=1'))['csrf']==renewed['csrf']
c0.jar.pop(LOGIN_COOKIE,None);c0.get('/login/token?verify=1',409)
c0.get('/lang?l=uz-Latn-x-new',303);assert 'Brauzer kiriş cookie'.encode() in c0.get('/login?init=1',409)
print('PASS: login cookie handshake, multi-tab stability, token expiry/renewal, forged cookie, missing cookie, origin and CSRF rejection, RU/UZ recovery.')
c=Client();c.get('/',303);c.get('/health/ready');c.request_headers={'HTTP_ORIGIN':'https://localhost','HTTP_SEC_FETCH_SITE':'same-origin'};c.login('test_admin','Test-only_2026-long!');assert 'Контроль и мониторинг' in c.get('/').decode();assert c.headers['Referrer-Policy']=='no-referrer';c.request_headers={}
print('PASS: login referrer policy same-origin, correct browser origin accepted, opaque and cross-site origins rejected.')
for route in ('/people/military','/people/civilian','/people/visitor','/permits','/events','/equipment','/reports','/settings'):c.get(route)
equipment_html=c.get('/equipment').decode()
assert re.search(r'/static/app\.js\?v=[a-f0-9]{12}',equipment_html)
assert 'onclick=' not in equipment_html and 'onsubmit=' not in equipment_html
static_app=c.get('/static/app.js')
assert b'data-device-info' in static_app and b'data-delete-device' in static_app
assert c.headers['Cache-Control']=='public, max-age=31536000, immutable'
# Invalid CSRF blocked before mutation.
c.post('/people/military',{'full_name':'Never created'},403,csrf=False)
# Upload/re-encode a synthetic non-person image; no genuine identity data.
from PIL import Image
img=io.BytesIO();Image.new('RGB',(32,32),'teal').save(img,'PNG');dataurl='data:image/png;base64,'+base64.b64encode(img.getvalue()).decode()
for cat,name in [('military','Тест 001'),('civilian','Тест 002'),('visitor','Тест 003')]:
    c.get('/people/'+cat+'?add=1');c.post('/people/'+cat,{'op':'save','full_name':name,'department':'Test','photo_data':dataurl if cat=='military' else ''})
with database() as d:
    people=d.all("SELECT * FROM people ORDER BY full_name");assert len(people)==3;pid=people[0]['id'];assert people[0]['photo'];assert people[0]['full_name']=='Тест 001'
    first_photo_path=people[0]['photo_path']
    first_photo=bytes(people[0]['photo'])
    assert first_photo_path.startswith('users/') and first_photo_path.endswith('.jpg')
    assert (Path(os.environ['MGSA_USERS_DIR'])/first_photo_path.split('/',1)[1]).read_bytes()==first_photo
photo_response=c.get('/photo/'+pid)
assert photo_response.startswith(b'\xff\xd8') and c.headers['Content-Type'].startswith('image/jpeg')
c.get('/photo/../not-a-person',404)
c.get('/people/military?edit='+pid);c.post('/people/military',{'op':'save','id':pid,'full_name':'Тест 001','department':'Updated','photo_data':dataurl})
with database() as d:
    first_photo_row=d.one('SELECT photo,photo_path FROM people WHERE id=?',(pid,))
    assert bytes(first_photo_row['photo'])==first_photo and first_photo_row['photo_path']==first_photo_path
    no_photo_id=d.one("SELECT id FROM people WHERE category='civilian'")['id']
fallback_response=c.get('/photo/'+no_photo_id)
assert fallback_response.startswith(b'<svg') and c.headers['Content-Type']=='image/svg+xml; charset=utf-8'
c.get('/permits');c.post('/permits',{'op':'create','person_id':pid,'starts_on':str(today()),'ends_on':str(today()),'reason':'Test only'})
c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'entry','state':'recorded','note':'Test'});c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'exit','state':'review','note':'Review only'})
events_html=c.get('/events').decode()
assert f'src="/photo/{pid}"' in events_html
with database() as d:
    v=dashboard(d);assert v['present']==1 and v['review']==1 and v['counts']['entry']==1;eid=d.one("SELECT id FROM events WHERE state='review'")['id']
c.get('/events');c.post('/events',{'op':'resolve','id':eid,'review_note':'Test reviewed','decision':'approve'});c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'exit','state':'recorded'})
with database() as d:
    v=dashboard(d);assert v['present']==0 and v['review']==0 and v['counts']['exit']==1
c.get('/lang?l=uz-Latn-x-new',303)
c.get('/equipment');c.post('/equipment',{'label':'Test device','model':'test','note':'No hardware'})
assert b'Test device' in c.get('/equipment')
# Device position is required to be one of the three supported directions.
with database() as d:device=d.one("SELECT id FROM devices WHERE label='Test device'")['id']
c.get('/equipment?edit='+device)
card={'op':'save','id':device,'label':'Test device','manufacturer':'Hikvision','model':'Test-only','serial':'demo','location':'Synthetic lab','ip':'192.168.254.22','port':'443','position':'1','username':'terminal-user','password':'Device-test-secret!','note':'No hardware'}
c.post('/equipment',{**card,'ip':'127.0.0.1'},400)
c.post('/equipment',{**card,'ip':'8.8.8.8'},400)
c.post('/equipment',{**card,'position':'2'},400)
c.post('/equipment',card)
assert b'192.168.254.22' in c.get('/equipment?detail='+device)
assert b'Kirish' in c.get('/equipment?detail='+device)
assert b'type="password"' in c.get('/equipment?edit='+device)
assert b'avvalgi parol saqlanadi' in c.get('/equipment?edit='+device)
listing=c.get('/equipment')
assert b'terminal-user' not in listing and b'Device-test-secret!' not in listing
assert b'title="Tahrirlash"' in listing and b'title="To&#39;liq ko&#39;rish"' in listing and b'title="O&#39;chirish"' in listing
detail_response=c.get('/equipment?info='+device)
device_info=json.loads(detail_response)
assert device_info['username']=='terminal-user' and device_info['password']=='Device-test-secret!'
assert c.headers['Cache-Control']=='no-store'
with database() as d:
    assert d.one('SELECT username,password FROM device_details WHERE device_id=?',(device,))=={
        'username':'terminal-user','password':'Device-test-secret!'}
c.post('/equipment',{**card,'password':''})
with database() as d:
    assert d.one('SELECT password FROM device_details WHERE device_id=?',(device,))['password']=='Device-test-secret!'
c.post('/equipment',{**card,'password':'Device-new-secret!'})
with database() as d:
    assert d.one('SELECT password FROM device_details WHERE device_id=?',(device,))['password']=='Device-new-secret!'
assert json.loads(c.get('/equipment?info='+device))['password']=='Device-new-secret!'
assert b'Test device' in c.get('/equipment?q=Synthetic')
assert b'Test device' not in c.get('/equipment?q=NoMatch')
with database() as d:
    assert d.one('SELECT position FROM device_details WHERE device_id=?',(device,))['position']==1
assert b'Updated' in c.get('/people/military?q=Updated&active=active')
assert 'Тест 001'.encode() not in c.get('/people/military?q=Updated&active=inactive')
assert 'Тест 001'.encode() in c.get('/permits?category=military&state=valid&q=Test')
assert 'Тест 001'.encode() not in c.get('/permits?category=visitor').split(b'<tbody>',1)[1].split(b'</tbody>',1)[0]
assert 'Тест 001'.encode() in c.get('/events?direction=entry&q=Test')
assert 'Тест 001'.encode() not in c.get('/events?direction=entry&q=NoMatch').split(b'<tbody>',1)[1].split(b'</tbody>',1)[0]
assert 'Тест 001'.encode() in c.get('/reports?format=csv&direction=entry&q=Test')
assert 'Тест 001'.encode() not in c.get('/reports?format=csv&direction=entry&q=NoMatch')
print('PASS: inventory details, private address validation, position validation and filtered reports.')
c.get('/reports');csv=c.get('/reports?format=csv');assert b'Test' not in csv or csv.startswith(b'\xef\xbb\xbf');assert 'Тест 001'.encode() in csv
xlsx=c.get('/reports?format=xlsx');assert zipfile.ZipFile(io.BytesIO(xlsx)).testzip() is None;assert 'Тест 001'.encode() in zipfile.ZipFile(io.BytesIO(xlsx)).read('xl/worksheets/sheet1.xml')
pdf=c.get('/reports?format=pdf');assert pdf.startswith(b'%PDF')
c.get('/settings');c.post('/settings',{'op':'create_user','username':'test_viewer','password':'Test-viewer_2026-long!','role':'viewer'})
v=Client();v.login('test_viewer','Test-viewer_2026-long!');v.get('/people/military');v.post('/people/military',{'op':'save','full_name':'Forbidden'},403);v.get('/reports?format=csv',403);v.get('/events/latest-review',403);v.get('/settings');v.post('/settings',{'op':'create_user','username':'no_access','password':'Test-only_2026-long!','role':'admin'},403)
v.get('/equipment?detail='+device);assert b'192.168.254.22' not in v.get('/equipment?detail='+device)
viewer_device_info=json.loads(v.get('/equipment?info='+device))
assert viewer_device_info['username'] is None and viewer_device_info['password'] is None
c.get('/settings');c.post('/settings',{'op':'create_user','username':'test_operator','password':'Test-operator_2026-long!','role':'operator'})
o=Client();o.login('test_operator','Test-operator_2026-long!');o.get('/equipment?edit='+device)
o.post('/equipment',{**card,'ip':'192.168.254.23','port':'1234','position':'-1'})
o.post('/equipment',{'op':'delete','id':device},403)
with database() as d:
    assert d.one('SELECT ip,port FROM device_details WHERE device_id=?',(device,))=={'ip':'192.168.254.22','port':443}
    assert d.one('SELECT position FROM device_details WHERE device_id=?',(device,))['position']==-1
    assert d.one('SELECT username,password FROM device_details WHERE device_id=?',(device,))=={
        'username':'terminal-user','password':'Device-new-secret!'}
    viewer_id=d.one("SELECT id FROM users WHERE username='test_viewer'")['id']
    event_id=d.one('SELECT id FROM events ORDER BY created_at DESC LIMIT 1')['id']
    d.write('INSERT INTO event_meta (event_id,device_id) VALUES (?,?)',(event_id,device))
c.post('/equipment',{'op':'delete','id':device})
with database() as d:
    assert d.one('SELECT COUNT(*) AS n FROM devices WHERE id=?',(device,))['n']==0
    assert d.one('SELECT COUNT(*) AS n FROM device_details WHERE device_id=?',(device,))['n']==0
    assert d.one('SELECT device_id FROM event_meta WHERE event_id=?',(event_id,))['device_id'] is None
    assert d.one('SELECT COUNT(*) AS n FROM events')['n']==3
c.get('/settings');c.post('/settings',{'op':'disable_user','id':viewer_id});v.get('/',303)
c.post('/settings',{'op':'enable_user','id':viewer_id});v.get('/',303)
v.login('test_viewer','Test-viewer_2026-long!')
c.get('/settings')
c.get('/lang?l=uz-Latn-x-new',303);assert 'Nazorat va monitoring' in c.get('/').decode();assert 'Harbiy xizmatçilar' in c.get('/people/military').decode()
for route in ('/people/civilian','/people/visitor','/permits','/events','/equipment','/reports','/settings'):c.get(route)
# Check archived person's permit is revoked, event records are preserved.
c.get('/people/military');c.post('/people/military',{'op':'archive','id':pid})
with database() as d:
    assert d.one('SELECT active FROM people WHERE id=?',(pid,))['active']==0;assert d.one('SELECT revoked FROM permits WHERE person_id=?',(pid,))['revoked']==1;assert d.one('SELECT COUNT(*) AS n FROM events')['n']==3;assert d.one('SELECT COUNT(*) AS n FROM audit')['n']>=12
c.get('/people/military?active=inactive');c.post('/people/military',{'op':'restore','id':pid})
with database() as d:
    assert d.one('SELECT active FROM people WHERE id=?',(pid,))['active']==1
    assert d.one('SELECT revoked FROM permits WHERE person_id=?',(pid,))['revoked']==1
print('PASS: viewer/operator restrictions, restore accounts without reviving sessions, restore manual record without renewing permit.')
c.get('/settings');c.post('/settings',{'op':'password','current_password':'Test-only_2026-long!','new_password':'Test-new_2026-long!'});c.get('/',303);c.login('test_admin','Test-new_2026-long!');c.post('/logout',{});c.get('/',303)
print('PASS: locales, all 9 routes, login/logout/password change, role restrictions, CSRF, 3 registries, photo, permits, events/review, occupancy, positioned equipment registry, CSV/XLSX/PDF, audit, archive.')
print('DB: PostgreSQL disposable test')

from fr_listener import MultipartParser, handle_event, parse_alert_part, TZ
import fr_listener as listener
from contextlib import redirect_stdout

async_started=threading.Event()
async_finished=threading.Event()
async_release=threading.Event()
async_calls=[]
async_lock=threading.Lock()
def slow_open_handler(terminal,*args,**kwargs):
    with async_lock:
        async_calls.append(terminal['device_id'])
        if len(async_calls)==2:
            async_started.set()
    async_release.wait(2)
    if len(async_calls)==2:
        async_finished.set()

async_event={'AccessControllerEvent':{'subEventType':21,'serialNo':'same-serial'}}
async_term_a={'name':'async-a','ip':'127.0.0.10','port':80,'username':'x','password':'x','device_id':'async-device-a'}
async_term_b={'name':'async-b','ip':'127.0.0.11','port':80,'username':'x','password':'x','device_id':'async-device-b'}
with patch.object(listener,'handle_event',side_effect=slow_open_handler):
    dispatch_start=time.perf_counter()
    listener._dispatch_stream_event(async_term_a,async_event)
    dispatch_ms=(time.perf_counter()-dispatch_start)*1000
    listener._dispatch_stream_event(async_term_a,async_event)
    listener._dispatch_stream_event(async_term_b,async_event)
    assert dispatch_ms<250 and async_started.wait(1)
    async_release.set()
    assert async_finished.wait(1)
assert len(async_calls)==2 and set(async_calls)=={'async-device-a','async-device-b'}
print(f'PASS: LOCK_OPEN dispatch asynchronous ({dispatch_ms:.1f} ms) and serialNo scoped per device.')

boundary='listener-regression'
frame=(b'--listener-regression\r\nContent-Type: application/json\r\n\r\n'
       b'{"eventType":"AccessControllerEvent"}\r\n--listener-regression\r\n'
       b'Content-Type: application/xml\r\n\r\n'
       b'<EventNotificationAlert><AccessControllerEvent><subEventType>75</subEventType></AccessControllerEvent></EventNotificationAlert>\r\n'
       b'--listener-regression--\r\n')
parser=MultipartParser(boundary);parts=[]
for offset in range(0,len(frame),11):parts.extend(parser.feed(frame[offset:offset+11]))
json_event,_=parse_alert_part(*parts[0]);xml_event,_=parse_alert_part(*parts[1])
assert json_event['eventType']=='AccessControllerEvent'
assert xml_event['AccessControllerEvent']['subEventType']=='75'
with database() as d:
    if not d.one('SELECT id FROM users WHERE username=?',('fr_system',)):
        d.write('INSERT INTO users VALUES (?,?,?,?,?,?)',(uid(),'fr_system',password_hash('Listener-test-only_2026!'),'operator',0,int(time.time())))
    d.write('UPDATE people SET reference=? WHERE id=?',('LISTENER-TEST-1',pid))
terminal={'name':'Test terminal','ip':'127.0.0.1','port':80,'direction':'entry','username':'test-user','password':'test-password'}
with database() as d:
    listener_device=uid()
    d.write('INSERT INTO devices (id,label,model,note,updated_at) VALUES (?,?,?,?,?)',
            (listener_device,'Test terminal','Test-only','',int(time.time())))
    d.write('''INSERT INTO device_details
               (device_id,manufacturer,serial,location,ip,port,username,password)
               VALUES (?,?,?,?,?,?,?,?)''',
            (listener_device,'Test','synthetic','test lab','127.0.0.1',80,'terminal-user','Device-only-secret!'))

from datetime import datetime, timedelta
serial_base=int(time.time_ns())
event={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'LISTENER-TEST-1','serialNo':serial_base,'currTemperature':'36.6','attendanceStatus':'checkIn'}}
known_output=io.StringIO()
with redirect_stdout(known_output):
    handle_event(terminal,event)
    with database() as d:
        known_event=d.one("SELECT id FROM events WHERE created_by=(SELECT id FROM users WHERE username='fr_system') ORDER BY created_at DESC LIMIT 1")['id']
        assert 'Harorat: 36.6°C' in d.one('SELECT note FROM events WHERE id=?',(known_event,))['note']
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':21,'serialNo':serial_base+10}})
known_payload=json.loads(known_output.getvalue())
assert list(known_payload)==['holat','name','id','harorat','vaqt','eshik_ochildi','bazada_bormi']
assert known_payload=={'holat':'kirish aniqlandi','name':'Тест 001','id':'LISTENER-TEST-1','harorat':36.6,'vaqt':event['dateTime'],'eshik_ochildi':True,'bazada_bormi':True}
known_failure={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':76,'employeeNoString':'LISTENER-TEST-1','serialNo':serial_base+30}}
with redirect_stdout(io.StringIO()):
    with patch('fr_listener.hikvision.open_door') as listener_open_door:
        handle_event(terminal,known_failure)
        listener_open_door.assert_not_called()
with database() as d:
    known_failure_row=d.one(
        """SELECT e.state,p.reference FROM events e
           JOIN event_meta em ON em.event_id=e.id
           JOIN people p ON p.id=e.person_id
           WHERE em.minor_code=76 ORDER BY e.created_at DESC LIMIT 1"""
    )
    assert known_failure_row=={'state':'denied','reference':'LISTENER-TEST-1'}
timeout_output=io.StringIO()
with redirect_stdout(timeout_output):
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'LISTENER-TEST-1','serialNo':serial_base+3}})
    pending=listener._PENDING_ACCESS_LOGS[listener._terminal_key(terminal)][-1]
    pending['created']=time.monotonic()-11
    listener._expire_pending_log(pending)
timeout_payload=json.loads(timeout_output.getvalue())
assert timeout_payload['eshik_ochildi'] is False and timeout_payload['bazada_bormi'] is True

duplicate_output=io.StringIO()
with redirect_stdout(duplicate_output):
    handle_event(terminal,event)
assert 'DUPLIKAT' in duplicate_output.getvalue()
close_output=io.StringIO()
with redirect_stdout(close_output):
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'subEventType':22,'serialNo':serial_base+11}})
assert close_output.getvalue()==''

face=b'\xff\xd8test-face-image\xff\xd9'
unknown_event={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'UNKNOWN-1','name':'Mehmon','currTemperature':'36.5','serialNo':serial_base+1}}
unknown_output=io.StringIO()
with redirect_stdout(unknown_output):
    with patch('fr_listener.hikvision.open_door') as listener_open_door:
        handle_event(terminal,unknown_event,face)
        listener_open_door.assert_not_called()
    pending=listener._PENDING_ACCESS_LOGS[listener._terminal_key(terminal)][-1]
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'subEventType':21,'serialNo':serial_base+12}})
    pending['created']=time.monotonic()-11
    listener._expire_pending_log(pending)
unknown_payload=json.loads(unknown_output.getvalue())
assert unknown_payload['name']=='Mehmon' and unknown_payload['id']=='UNKNOWN-1'
assert unknown_payload['bazada_bormi'] is False and unknown_payload['eshik_ochildi'] is False
with database() as d:
    unknown_row=d.one("SELECT id FROM events WHERE person_id IS NULL AND state='review' ORDER BY created_at DESC LIMIT 1")
    assert unknown_row
    unknown_event_id=unknown_row['id']
    unknown_meta=d.one('SELECT snapshot,snapshot_path,temperature FROM event_meta WHERE event_id=?',(unknown_event_id,))
    assert bytes(unknown_meta['snapshot'])==face
    assert unknown_meta['snapshot_path']==f'events/{unknown_event_id}.jpg'
    assert unknown_meta['temperature']==36.5
    snapshot_file=Path(os.environ['MGSA_EVENTS_DIR'])/f'{unknown_event_id}.jpg'
    assert snapshot_file.read_bytes()==face
review_client=Client();review_client.login('test_admin','Test-new_2026-long!')
review_payload=json.loads(review_client.get('/events/latest-review'))
assert review_payload['found'] and review_payload['has_snapshot'] and review_payload['snapshot_url']
assert review_payload['temperature']==36.5 and review_payload['terminal_name']=='Test terminal'
assert review_client.get(review_payload['snapshot_url'])==face
review_client.get('/snapshot/../outside',404)
unknown_history=review_client.get('/events').decode()
assert f'src="/snapshot/{unknown_event_id}"' in unknown_history
snapshot_file.unlink()
assert review_client.get(f'/snapshot/{unknown_event_id}')==face

with patch('app.hikvision.open_door',return_value=(True,200,'ok')) as open_door:
    review_client.post('/events',{'op':'resolve','id':unknown_event_id,'decision':'approve'})
    open_door.assert_called_once_with(
        '127.0.0.1',80,door_id=1,username='terminal-user',password='Device-only-secret!',
    )
with database() as d:
    approved=d.one('SELECT state,review_note,reviewed_by,reviewed_at FROM events WHERE id=?',(unknown_event_id,))
    assert approved['state']=='recorded'
    assert approved['review_note']=='Admin tomonidan ruxsat etildi (eshik ochildi)'
    assert approved['reviewed_by'] and approved['reviewed_at']
    assert d.one("SELECT COUNT(*) AS n FROM audit WHERE action='event.review' AND object_id=?",(unknown_event_id,))['n']==1
    suppression=d.one(
        'SELECT ip,port,event_id,expires_at FROM door_open_suppressions WHERE ip=? AND port=?',
        ('127.0.0.1',80),
    )
    assert suppression and suppression['event_id']==unknown_event_id
assert listener._consume_platform_open_suppression(terminal)
assert not listener._consume_platform_open_suppression(terminal)

denied_event={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':76,'employeeNoString':'UNKNOWN-2','name':'Mehmon 2','serialNo':serial_base+20}}
with redirect_stdout(io.StringIO()):
    handle_event(terminal,denied_event,face)
with database() as d:
    denied_id=d.one("SELECT id FROM events WHERE state='review' AND person_id IS NULL ORDER BY created_at DESC LIMIT 1")['id']
with patch('app.hikvision.open_door') as open_door:
    review_client.post('/events',{'op':'resolve','id':denied_id,'decision':'deny'})
    open_door.assert_not_called()
with database() as d:
    denied=d.one('SELECT state,review_note,reviewed_by,reviewed_at FROM events WHERE id=?',(denied_id,))
    assert denied['state']=='denied'
    assert denied['review_note']=='Admin tomonidan ruxsat etilmadi'
    assert denied['reviewed_by'] and denied['reviewed_at']
    assert d.one("SELECT COUNT(*) AS n FROM audit WHERE action='event.review' AND object_id=?",(denied_id,))['n']==1

failed_event={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':76,'employeeNoString':'UNKNOWN-3','name':'Mehmon 3','serialNo':serial_base+21}}
with redirect_stdout(io.StringIO()):
    handle_event(terminal,failed_event,face)
with database() as d:
    failed_id=d.one("SELECT id FROM events WHERE state='review' AND person_id IS NULL ORDER BY created_at DESC LIMIT 1")['id']
with patch('app.hikvision.open_door',return_value=(False,500,'synthetic failure')):
    review_client.post('/events',{'op':'resolve','id':failed_id,'decision':'approve'},502)
with database() as d:
    failed=d.one('SELECT state,reviewed_by,reviewed_at FROM events WHERE id=?',(failed_id,))
    assert failed['state']=='review' and failed['reviewed_by'] is None and failed['reviewed_at'] is None
print('PASS: event snapshots stored to disk, BYTEA fallback, review metadata, approve/deny and door failure semantics.')

listener._LAST_FACE_EVENT_TIME.pop(listener._terminal_key(terminal), None)
listener._LAST_OPEN_SIGNAL.pop(listener._terminal_key(terminal), None)
with database() as d:
    d.write('UPDATE device_details SET position=-1 WHERE device_id=?',(listener_device,))
live_snapshot=b'\xff\xd8domophone-live-frame\xff\xd9'
domophone_serial=serial_base+50
domophone_output=io.StringIO()
with redirect_stdout(domophone_output), patch(
    'fr_listener.hikvision.capture_snapshot',return_value=live_snapshot,
) as capture:
    handle_event(
        terminal,
        {'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{
            'majorEventType':5,'subEventType':21,'serialNo':domophone_serial,'currTemperature':'36.7',
        }},
    )
    capture.assert_called_once_with(
        '127.0.0.1',80,'test-user','test-password',channel=1,
    )
with database() as d:
    domophone_row=d.one(
        """SELECT e.id,e.person_id,e.direction,e.state,e.note,p.reference,em.device_id,em.minor_code,
                  em.snapshot,em.snapshot_path,em.temperature
           FROM events e LEFT JOIN people p ON p.id=e.person_id
           JOIN event_meta em ON em.event_id=e.id
           WHERE em.minor_code=21 ORDER BY e.created_at DESC LIMIT 1"""
    )
    assert domophone_row['direction']=='exit' and domophone_row['state']=='recorded'
    assert domophone_row['person_id'] is None and domophone_row['reference'] is None
    assert domophone_row['device_id']==listener_device
    assert domophone_row['note'].startswith('Domofon orqali eshik ochildi (terminaldan rasm olindi)')
    assert domophone_row['temperature']==36.7 and bytes(domophone_row['snapshot'])==live_snapshot
    assert domophone_row['snapshot_path']==f"events/{domophone_row['id']}.jpg"
domophone_file=Path(os.environ['MGSA_EVENTS_DIR'])/f"{domophone_row['id']}.jpg"
assert domophone_file.read_bytes()==live_snapshot
domophone_log=json.loads(domophone_output.getvalue())
assert domophone_log['holat']=='domofon orqali eshik ochildi'
assert domophone_log['name']=="Noma'lum shaxs" and domophone_log['eshik_ochildi'] is True
assert domophone_log['rasm_saqlandi'] is True and domophone_log['rasm_yoli']==domophone_row['snapshot_path']
domophone_history=review_client.get('/events').decode()
assert f'src="/snapshot/{domophone_row["id"]}"' in domophone_history
assert review_client.get(f'/snapshot/{domophone_row["id"]}')==live_snapshot
with redirect_stdout(io.StringIO()):
    handle_event(
        terminal,
        {'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{
            'majorEventType':5,'subEventType':1024,'serialNo':domophone_serial+1,
        }},
    )
with database() as d:
    assert d.one('SELECT COUNT(*) AS n FROM event_meta WHERE minor_code=21')['n']==1
    d.write('UPDATE device_details SET position=0 WHERE device_id=?',(listener_device,))
print('PASS: door-phone lock-open snapshot/event, direction, event history image, and paired remote-open de-duplication.')

with database() as d:
    before_events=d.one("SELECT COUNT(*) AS n FROM events WHERE created_by=(SELECT id FROM users WHERE username='fr_system')")['n']
stale_output=io.StringIO()
with redirect_stdout(stale_output):
    old_time=(datetime.now(TZ)-timedelta(seconds=61)).isoformat()
    handle_event(terminal,{'dateTime':old_time,'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'UNKNOWN-OLD','serialNo':serial_base+2}})
with database() as d:
    assert d.one("SELECT COUNT(*) AS n FROM events WHERE created_by=(SELECT id FROM users WHERE username='fr_system')")['n']==before_events
assert 'ESKI' in stale_output.getvalue()
print('PASS: JSON logging, temperature, lock correlation, LOCK_CLOSE suppression, unknown snapshots/review, duplicate and 60-second filters.')

from requests.auth import HTTPDigestAuth
import hikvision


class FaceResponse:
    status_code=200
    text='{"statusCode":1,"subStatusCode":"ok","MatchList":{"MatchListObject":[{"faceURL":"/ISAPI/face/101.jpg"}]}}'
    content=b'\xff\xd8terminal-first-photo\xff\xd9'
    def raise_for_status(self):pass
    def json(self):return json.loads(self.text)


search_response=FaceResponse()
image_response=FaceResponse()
with patch('hikvision.requests.post',return_value=search_response) as search, \
     patch('hikvision.requests.get',return_value=image_response) as download:
    result=hikvision.fetch_user_face('192.168.254.44',80,None,username='terminal-user',password='synthetic-only',employee_no='TERMINAL-101')
assert result==image_response.content
assert search.call_args.args[0].endswith('/ISAPI/Intelligent/FDLib/FDSearch?format=json')
assert search.call_args.kwargs['json']['FDSearchDescription']['FPID']=='TERMINAL-101'
assert isinstance(search.call_args.kwargs['auth'],HTTPDigestAuth)
assert download.call_args.args[0]=='http://192.168.254.44:80/ISAPI/face/101.jpg'
assert isinstance(download.call_args.kwargs['auth'],HTTPDigestAuth)
try:
    hikvision.fetch_user_face('192.168.254.44',80,'http://example.invalid/face.jpg',username='terminal-user',password='synthetic-only')
except ValueError:
    pass
else:
    raise AssertionError('Hikvision face URL allowed an external host')
print('PASS: Digest-authenticated FDSearch/faceURL fetching and terminal-host validation.')

class SnapshotResponse:
    def __init__(self,status,content_type,content):
        self.status_code=status
        self.headers={'Content-Type':content_type}
        self.content=content

snapshot_image=b'\xff\xd8synthetic-live-frame\xff\xd9'
class SnapshotSession:
    def __init__(self):
        self.calls=[]
        self.responses=[
            SnapshotResponse(404,'text/plain',b'not found'),
            SnapshotResponse(200,'image/jpeg',snapshot_image),
        ]
    def __enter__(self):return self
    def __exit__(self,*args):return False
    def get(self,*args,**kwargs):
        self.calls.append((args,kwargs))
        return self.responses.pop(0)

snapshot_session=SnapshotSession()
with patch('hikvision._capture_rtsp_snapshot',return_value=None) as rtsp_first, \
     patch('hikvision.requests.Session',return_value=snapshot_session):
    captured=hikvision.capture_snapshot(
        '192.168.254.44',80,'terminal-user','synthetic-only',channel=1,
    )
assert captured==snapshot_image
rtsp_first.assert_called_once_with('192.168.254.44','terminal-user','synthetic-only')
assert [call[0][0].split('/channels/')[1].split('/')[0] for call in snapshot_session.calls]==['101','1']
assert all(call[1]['timeout']==(2,4) for call in snapshot_session.calls)
assert all(isinstance(call[1]['auth'],HTTPDigestAuth) for call in snapshot_session.calls)
print('PASS: Digest-authenticated live snapshot capture, channel fallback, JPEG validation, and timeout.')

class FakeCapture:
    def __init__(self):self.url='';self.params=None;self.options=None;self.released=False
    def open(self,url,backend,params):
        import os
        self.url=url;self.params=params;self.options=os.environ.get('OPENCV_FFMPEG_CAPTURE_OPTIONS');return True
    def read(self):return True,object()
    def release(self):self.released=True

class FakeEncoded:
    def tobytes(self):return snapshot_image

fake_capture=FakeCapture()
fake_cv2=type('FakeCV2',(),{
    'CAP_PROP_OPEN_TIMEOUT_MSEC':53,
    'CAP_PROP_READ_TIMEOUT_MSEC':54,
    'CAP_FFMPEG':1900,
    'VideoCapture':lambda *args:fake_capture,
    'imencode':staticmethod(lambda extension,frame:(extension=='.jpg',FakeEncoded())),
})()
with patch.dict(sys.modules,{'cv2':fake_cv2}):
    rtsp_image=hikvision._capture_rtsp_snapshot(
        '192.168.254.44','camera user','synthetic/password',
    )
assert rtsp_image==snapshot_image
assert 'camera%20user:synthetic%2Fpassword@' in fake_capture.url
assert fake_capture.url.endswith('/Streaming/Channels/102')
assert fake_capture.params==[53,2000,54,4000]
assert fake_capture.options=='rtsp_transport;tcp' and fake_capture.released
print('PASS: RTSP fallback encodes one frame as JPEG and applies open/read timeouts.')
