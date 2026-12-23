"""Run against a disposable database only. Test data are fictional."""
import os,tempfile,sys,time,re,io,urllib.parse,zipfile,json,base64
from pathlib import Path
from http.cookies import SimpleCookie
from wsgiref.util import setup_testing_defaults
PG='--postgres-test' in sys.argv
os.environ['MGSA_TEST_MODE']='1'
if PG:
    if not re.fullmatch(r'mgsa_test_[a-f0-9]{12}',os.environ.get('MGSA_DB','')) or os.environ.get('MGSA_TEST_SQLITE'):raise SystemExit('Refusing tests outside disposable PostgreSQL database')
else:
    td=tempfile.TemporaryDirectory();os.environ['MGSA_TEST_SQLITE']=str(Path(td.name)/'test.sqlite')
keydir=tempfile.TemporaryDirectory();keypath=Path(keydir.name)/'key';keypath.write_text(os.urandom(32).hex());os.environ['MGSA_LOGIN_SECRET_FILE']=str(keypath)
from app import application,LOCALES,today,dashboard,TEMPLATES
from db import init_db,database,uid,ready
from security import password_hash,LOGIN_COOKIE,LOGIN_TTL,issue_login_cookie,read_login_cookie
from unittest.mock import patch
import equipment as netdiag
init_db();assert ready()
# Model a previous deployment by dropping only extension tables in this disposable DB.
legacy=uid()
with database() as d:
    d.write('DROP TABLE device_checks');d.write('DROP TABLE device_details')
    d.write('INSERT INTO devices VALUES (?,?,?,?,?,?,?)',(legacy,'Legacy test device','other','legacy','not_checked','preserve',int(time.time())))
init_db();init_db();assert ready()
with database() as d:
    assert d.one('SELECT note FROM devices WHERE id=?',(legacy,))['note']=='preserve'
    assert d.one('SELECT check_state FROM device_details WHERE device_id=?',(legacy,))['check_state']=='tcp_not_checked'
print('PASS: additive migration preserves legacy devices and is idempotent.')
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
# Invalid CSRF blocked before mutation.
c.post('/people/military',{'full_name':'Never created'},403,csrf=False)
# Upload/re-encode a synthetic non-person image; no genuine identity data.
from PIL import Image
img=io.BytesIO();Image.new('RGB',(32,32),'teal').save(img,'PNG');dataurl='data:image/png;base64,'+base64.b64encode(img.getvalue()).decode()
for cat,name in [('military','Тест 001'),('civilian','Тест 002'),('visitor','Тест 003')]:
    c.get('/people/'+cat+'?add=1');c.post('/people/'+cat,{'op':'save','full_name':name,'department':'Test','photo_data':dataurl if cat=='military' else ''})
with database() as d:
    people=d.all('SELECT * FROM people ORDER BY full_name');assert len(people)==3;pid=people[0]['id'];assert people[0]['photo'];assert people[0]['full_name']=='Тест 001'
assert c.get('/photo/'+pid).startswith(b'\xff\xd8');c.get('/people/military?edit='+pid);c.post('/people/military',{'op':'save','id':pid,'full_name':'Тест 001','department':'Updated'})
c.get('/permits');c.post('/permits',{'op':'create','person_id':pid,'starts_on':str(today()),'ends_on':str(today()),'reason':'Test only'})
c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'entry','state':'recorded','note':'Test'});c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'exit','state':'review','note':'Review only'})
with database() as d:
    v=dashboard(d);assert v['present']==1 and v['review']==1 and v['counts']['entry']==1;eid=d.one("SELECT id FROM events WHERE state='review'")['id']
c.get('/events');c.post('/events',{'op':'resolve','id':eid,'review_note':'Test reviewed'});c.get('/events');c.post('/events',{'op':'create','person_id':pid,'direction':'exit','state':'recorded'})
with database() as d:
    v=dashboard(d);assert v['present']==0 and v['review']==0 and v['counts']['exit']==1
c.get('/equipment');c.post('/equipment',{'label':'Test device','kind':'terminal','model':'test','state':'not_checked','note':'No hardware'})
assert b'Test device' in c.get('/equipment')
# New card and read-only TCP diagnostic; all sockets mocked, no real network/device is contacted.
with database() as d:device=d.one("SELECT id FROM devices WHERE label='Test device'")['id']
c.get('/equipment?edit='+device)
card={'op':'save','id':device,'label':'Test device','kind':'terminal','manufacturer':'Hikvision','model':'Test-only','serial':'demo','firmware':'demo','location':'Synthetic lab','ip':'192.168.254.22','port':'443','state':'not_checked','note':'No hardware'}
c.post('/equipment',{**card,'ip':'127.0.0.1'},400)
c.post('/equipment',{**card,'ip':'8.8.8.8'},400)
c.post('/equipment',card)
assert b'192.168.254.22' in c.get('/equipment?detail='+device)
assert b'Test device' in c.get('/equipment?q=Synthetic&kind=terminal')
assert b'Test device' not in c.get('/equipment?q=NoMatch')
with patch.object(netdiag,'allowed_endpoints',return_value=frozenset()),patch.object(netdiag.socket,'socket') as sock:
    c.post('/equipment',{'op':'probe','id':device},403);sock.assert_not_called()
with patch.object(netdiag,'allowed_endpoints',return_value=frozenset({('192.168.254.22',443)})),patch.object(netdiag.socket,'socket') as sock:
    conn=sock.return_value.__enter__.return_value
    c.post('/equipment',{'op':'probe','id':device});conn.connect.assert_called_once_with(('192.168.254.22',443));conn.send.assert_not_called();conn.sendall.assert_not_called()
    c.post('/equipment',{'op':'probe','id':device},429)
with database() as d:
    assert d.one('SELECT check_state FROM device_details WHERE device_id=?',(device,))['check_state']=='tcp_reachable'
    assert d.one('SELECT COUNT(*) AS n FROM device_checks WHERE device_id=?',(device,))['n']==1
c.get('/equipment?detail='+device)
c.post('/equipment',{**card,'port':'444'});assert 'Не проверялось'.encode() in c.get('/equipment?detail='+device)
c.post('/equipment',{'op':'archive','id':device});assert b'Test device' not in c.get('/equipment');assert b'Test device' in c.get('/equipment?archived=inactive')
c.post('/equipment',{'op':'restore','id':device});assert b'Test device' in c.get('/equipment')
# Frozen network authorization and failure histories.
with patch.object(netdiag,'allowed_endpoints',return_value=frozenset({('192.168.254.22',444)})),patch.object(netdiag.socket,'socket') as sock:
    sock.return_value.__enter__.return_value.connect.side_effect=ConnectionRefusedError()
    c.post('/equipment',{'op':'probe','id':device})
with database() as d:assert d.one('SELECT check_state FROM device_details WHERE device_id=?',(device,))['check_state']=='tcp_unreachable'
assert b'Updated' in c.get('/people/military?q=Updated&active=active')
assert 'Тест 001'.encode() not in c.get('/people/military?q=Updated&active=inactive')
assert 'Тест 001'.encode() in c.get('/permits?category=military&state=valid&q=Test')
assert 'Тест 001'.encode() not in c.get('/permits?category=visitor').split(b'<tbody>',1)[1].split(b'</tbody>',1)[0]
assert 'Тест 001'.encode() in c.get('/events?direction=entry&q=Test')
assert 'Тест 001'.encode() not in c.get('/events?direction=entry&q=NoMatch').split(b'<tbody>',1)[1].split(b'</tbody>',1)[0]
assert 'Тест 001'.encode() in c.get('/reports?format=csv&direction=entry&q=Test')
assert 'Тест 001'.encode() not in c.get('/reports?format=csv&direction=entry&q=NoMatch')
print('PASS: inventory details, exact endpoint authorization, TCP success/failure (mocked), throttling, no payload, archive/restore and filtered reports.')
c.get('/reports');csv=c.get('/reports?format=csv');assert b'Test' not in csv or csv.startswith(b'\xef\xbb\xbf');assert 'Тест 001'.encode() in csv
xlsx=c.get('/reports?format=xlsx');assert zipfile.ZipFile(io.BytesIO(xlsx)).testzip() is None;assert 'Тест 001'.encode() in zipfile.ZipFile(io.BytesIO(xlsx)).read('xl/worksheets/sheet1.xml')
pdf=c.get('/reports?format=pdf');assert pdf.startswith(b'%PDF')
c.get('/settings');c.post('/settings',{'op':'create_user','username':'test_viewer','password':'Test-viewer_2026-long!','role':'viewer'})
v=Client();v.login('test_viewer','Test-viewer_2026-long!');v.get('/people/military');v.post('/people/military',{'op':'save','full_name':'Forbidden'},403);v.get('/reports?format=csv',403);v.get('/settings');v.post('/settings',{'op':'create_user','username':'no_access','password':'Test-only_2026-long!','role':'admin'},403)
v.get('/equipment?detail='+device);assert b'192.168.254.22' not in v.get('/equipment?detail='+device)
v.post('/equipment',{'op':'probe','id':device},403)
c.get('/settings');c.post('/settings',{'op':'create_user','username':'test_operator','password':'Test-operator_2026-long!','role':'operator'})
o=Client();o.login('test_operator','Test-operator_2026-long!');o.get('/equipment?edit='+device)
o.post('/equipment',{**card,'ip':'192.168.254.23','port':'1234'})
o.post('/equipment',{'op':'probe','id':device},403)
with database() as d:
    assert d.one('SELECT ip,port FROM device_details WHERE device_id=?',(device,))=={'ip':'192.168.254.22','port':444}
    viewer_id=d.one("SELECT id FROM users WHERE username='test_viewer'")['id']
c.get('/settings');c.post('/settings',{'op':'disable_user','id':viewer_id});v.get('/',303)
c.post('/settings',{'op':'enable_user','id':viewer_id});v.get('/',303)
v.login('test_viewer','Test-viewer_2026-long!')
c.get('/settings?q=device.probe')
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
print('PASS: locales, all 9 routes, login/logout/password change, role restrictions, CSRF, 3 registries, photo, permits, events/review, occupancy, equipment registry, CSV/XLSX/PDF, audit, archive.')
print('DB:', 'PostgreSQL disposable test' if PG else 'SQLite disposable test; PostgreSQL deployment is not validated locally')

from fr_listener import MultipartParser, handle_event, parse_alert_part, TZ
import fr_listener as listener
from contextlib import redirect_stdout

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
    if not d.one('SELECT id FROM people WHERE reference=?',('__unknown__',)):
        d.write('INSERT INTO people VALUES (?,?,?,?,?,?,?,?,?,?,?)',(uid(),'visitor',"Noma'lum",'','','','__unknown__',0,None,int(time.time()),int(time.time())))
    d.write('UPDATE people SET reference=? WHERE id=?',('LISTENER-TEST-1',pid))
terminal={'name':'Test terminal','ip':'127.0.0.1','port':80,'direction':'entry'}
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
timeout_output=io.StringIO()
with redirect_stdout(timeout_output):
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'LISTENER-TEST-1','serialNo':serial_base+3}})
    pending=listener._PENDING_ACCESS_LOGS['127.0.0.1'][-1]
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
unknown_event={'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'majorEventType':5,'subEventType':75,'employeeNoString':'UNKNOWN-1','name':'Mehmon','serialNo':serial_base+1}}
unknown_output=io.StringIO()
with redirect_stdout(unknown_output):
    handle_event(terminal,unknown_event,face)
    pending=listener._PENDING_ACCESS_LOGS['127.0.0.1'][-1]
    handle_event(terminal,{'dateTime':datetime.now(TZ).isoformat(),'AccessControllerEvent':{'subEventType':21,'serialNo':serial_base+12}})
    pending['created']=time.monotonic()-11
    listener._expire_pending_log(pending)
unknown_payload=json.loads(unknown_output.getvalue())
assert unknown_payload['name']=='Mehmon' and unknown_payload['id']=='UNKNOWN-1'
assert unknown_payload['bazada_bormi'] is False and unknown_payload['eshik_ochildi'] is False
with database() as d:
    unknown_row=d.one("SELECT id FROM events WHERE person_id=(SELECT id FROM people WHERE reference='__unknown__') ORDER BY created_at DESC LIMIT 1")
    assert unknown_row
    assert d.one('SELECT snapshot FROM event_meta WHERE event_id=?',(unknown_row['id'],))['snapshot']==face
review_client=Client();review_client.login('test_admin','Test-new_2026-long!')
review_payload=json.loads(review_client.get('/events/latest-review'))
assert review_payload['found'] and review_payload['has_snapshot'] and review_payload['snapshot_url']
assert review_client.get(review_payload['snapshot_url'])==face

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
