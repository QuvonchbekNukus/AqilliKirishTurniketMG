from __future__ import annotations
import base64, datetime as dt, hashlib, hmac, io, json, logging, os, re, time, urllib.parse
from pathlib import Path
from http.cookies import SimpleCookie
from zoneinfo import ZoneInfo
from jinja2 import Environment, FileSystemLoader, select_autoescape
from db import database, ensure_system_records, uid, ready, VERSION
from event_snapshots import read_event_snapshot
from people_photos import (
    is_safe_profile_photo_path,
    profile_photo_exists,
    read_profile_photo,
    store_first_profile_photo,
)
from security import token, digest, verify, password_hash, valid_password, USERNAME, DUMMY, LOGIN_COOKIE, LOGIN_TTL, issue_login_cookie, read_login_cookie
import reports
import equipment as inventory
import hikvision

ROOT = Path(__file__).resolve().parent
ASSET_VERSIONS = {
    name: hashlib.sha256((ROOT / 'static' / name).read_bytes()).hexdigest()[:12]
    for name in ('app.js', 'style.css')
}
LOCALES = {k: json.loads((ROOT / 'locales' / f'{k}.json').read_text()) for k in ('ru', 'uz-Latn-x-new')}
assert set(LOCALES['ru']) == set(LOCALES['uz-Latn-x-new'])
TEMPLATES = Environment(loader=FileSystemLoader(ROOT / 'templates'), autoescape=select_autoescape(['html']), trim_blocks=True, lstrip_blocks=True)
TZ = ZoneInfo('Asia/Tashkent')
CATEGORIES = ('military', 'civilian', 'visitor')
ROLES = ('admin', 'operator', 'viewer')
MENU = ('/', '/people/military', '/people/civilian', '/people/visitor', '/permits', '/events', '/equipment', '/reports', '/settings')
KEYS = ('monitor', 'military', 'civilian', 'visitor', 'permits', 'events', 'equipment', 'reports', 'settings')
HEX = re.compile(r'^[a-f0-9]{32}$')
COOKIE = 'mgsa_session'
MAX_BODY = 1500000
LOG = logging.getLogger('mgsa')


class Problem(Exception):
    def __init__(self, key='bad_input', status=400):
        self.key = key
        self.status = status


def _hikvision_config(action, reference):
    if not reference or reference == '__unknown__':
        return None
    ip = os.environ.get('HIK_ENTRY_IP', '').strip()
    username = os.environ.get('HIK_USER', '').strip()
    password = os.environ.get('HIK_PASSWORD', '')
    try:
        port = int(os.environ.get('HIK_ENTRY_PORT', '80'))
    except ValueError:
        LOG.error('Hikvision %s failed for ref=%s: HIK_ENTRY_PORT is invalid', action, reference)
        return None
    if not ip or not username or not password:
        LOG.error('Hikvision %s not synchronized for ref=%s: HIK_ENTRY_IP/HIK_USER/HIK_PASSWORD is not configured', action, reference)
        return None
    return ip, port, username, password


def _sync_hikvision_person(reference, full_name, photo=None):
    config = _hikvision_config('person sync', reference)
    if not config:
        return False
    ip, port, username, password = config
    try:
        ok, detail = hikvision.sync_person(
            ip, port, reference, full_name, photo,
            username=username, password=password,
        )
        if not ok:
            LOG.error('Hikvision person sync failed for ref=%s: %s', reference, detail)
        return bool(ok)
    except Exception as e:
        LOG.error('Hikvision person sync failed for ref=%s: %s: %s', reference, type(e).__name__, e)
        return False


def _delete_hikvision_person(reference):
    config = _hikvision_config('person delete', reference)
    if not config:
        return False
    ip, port, username, password = config
    try:
        ok, status, detail = hikvision.delete_person(
            ip, port, reference, username=username, password=password,
        )
        if not ok:
            LOG.error('Hikvision person delete failed for ref=%s: HTTP %s %s', reference, status, detail)
        return bool(ok)
    except Exception as e:
        LOG.error('Hikvision person delete failed for ref=%s: %s: %s', reference, type(e).__name__, e)
        return False


def now():
    return int(time.time())


def today():
    return dt.datetime.now(TZ).date()


def display(ts):
    return dt.datetime.fromtimestamp(ts / 1000000 if ts > 10**12 else ts, TZ).strftime('%d.%m.%Y %H:%M:%S') if ts else '—'


def day_start(day):
    return int(dt.datetime.combine(day, dt.time.min, tzinfo=TZ).timestamp())


def val(f, k, limit=160, required=False):
    v = f.get(k, '').strip()
    if len(v) > limit or any(ord(c) < 32 and c not in '\t\n\r' for c in v) or (required and not v):
        raise Problem()
    return v


def like_term(text):
    return '%' + text.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'


def search_clause(columns, text):
    return '(' + ' OR '.join('LOWER(COALESCE(' + col + ",'')) LIKE LOWER(?) ESCAPE '!'" for col in columns) + ')', [like_term(text)] * len(columns)


def filter_query(q, key, allowed, default='all'):
    v = q.get(key, default)
    if v not in allowed:
        raise Problem()
    return v


def query_extra(**kwargs):
    return '&' + urllib.parse.urlencode(kwargs)


def identifier(v):
    if not HEX.fullmatch(v):
        raise Problem('not_found', 404)
    return v


def parse_date(v):
    try:
        return dt.date.fromisoformat(v)
    except (ValueError, TypeError):
        raise Problem()


def parse_fields(raw):
    try:
        q = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=40, encoding='utf-8', errors='strict')
    except (ValueError, UnicodeError):
        raise Problem()
    if any(len(a) != 1 for a in q.values()):
        raise Problem()
    return {k: a[0] for k, a in q.items()}


def get_cookie(env, key):
    try:
        c = SimpleCookie()
        c.load(env.get('HTTP_COOKIE', ''))
        return c[key].value if key in c else ''
    except Exception:
        return ''


def ck(key, value, max_age=36000, http_only=True):
    return ('Set-Cookie', f'{key}={value}; Path=/; Max-Age={max_age}; Secure; SameSite=Strict' + ('; HttpOnly' if http_only else ''))


def resp(status, body=b'', mime='text/html; charset=utf-8', headers=None):
    if isinstance(body, str):
        body = body.encode('utf-8')
    return status, body, [('Content-Type', mime), *list(headers or [])]


def redirect(path, headers=None):
    return resp(303, b'', headers=[('Location', path), *list(headers or [])])


def page_num(q):
    try:
        return min(10000, max(1, int(q.get('page', '1'))))
    except (TypeError, ValueError):
        raise Problem()


def photo_data(f):
    v = f.get('photo_data', '')
    if not v:
        return None
    try:
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = 12000000
        head, b64 = v.split(',', 1)
        assert head in ('data:image/jpeg;base64', 'data:image/png;base64') and len(b64) < 1400000
        raw = base64.b64decode(b64, validate=True)
        assert len(raw) <= 1024 * 1024
        with Image.open(io.BytesIO(raw)) as im:
            assert im.format in ('JPEG', 'PNG') and im.width * im.height <= 12000000
            im = ImageOps.exif_transpose(im)
            im.thumbnail((480, 480))
            out = io.BytesIO()
            im.convert('RGB').save(out, 'JPEG', quality=88, optimize=True)
            return out.getvalue()
    except Exception:
        raise Problem('photo_error')


def view(lang, user, csrf, section, template, **ctx):
    t = LOCALES[lang].get
    return resp(200, TEMPLATES.get_template(template).render(t=t, lang=lang, user=user, csrf=csrf, section=section, menu=list(zip(MENU, KEYS)), version=VERSION, asset_versions=ASSET_VERSIONS, display=display, **ctx))


def note_page(lang, user, csrf, section, key, status):
    s, b, h = view(lang, user, csrf, section, 'message.html', message=key)
    return status, b, h


def permit_status(row):
    if row['revoked']:
        return 'revoked'
    if row['starts_on'] > str(today()):
        return 'future'
    return 'expired' if row['ends_on'] < str(today()) else 'valid'


def auth(d, env):
    tok = get_cookie(env, COOKIE)
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', tok):
        return None
    return d.one('SELECT u.id,u.username,u.role,s.csrf,s.token_hash FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>? AND u.active=1', (digest(tok), now()))


def require(user, roles):
    if user['role'] not in roles:
        raise Problem('denied', 403)


def audit(d, user, action, obj=''):
    d.audit(user['id'], action, obj)


def _register_door_open_suppression(ip, port, event_id):
    expires_at = now() + 10
    with database() as marker_db:
        marker_db.write('DELETE FROM door_open_suppressions WHERE expires_at<=?', (now(),))
        marker_db.write(
            """INSERT INTO door_open_suppressions (ip,port,event_id,expires_at)
               VALUES (?,?,?,?)
               ON CONFLICT (ip,port) DO UPDATE
               SET event_id=EXCLUDED.event_id,expires_at=EXCLUDED.expires_at""",
            (ip, port, event_id, expires_at),
        )


def _clear_door_open_suppression(ip, port, event_id):
    try:
        with database() as marker_db:
            marker_db.write(
                'DELETE FROM door_open_suppressions WHERE ip=? AND port=? AND event_id=?',
                (ip, port, event_id),
            )
    except Exception as exc:
        LOG.error(
            'Could not clear door-open suppression for event %s: %s: %s',
            event_id, type(exc).__name__, exc,
        )


def selection(d):
    return d.all('SELECT id,full_name,category FROM people WHERE active=1 ORDER BY full_name LIMIT 2000')


def get_person(d, pid):
    p = d.one('SELECT id,category,full_name,active,reference FROM people WHERE id=?', (identifier(pid),))
    if not p:
        raise Problem('not_found', 404)
    return p


def date_range(q):
    a = parse_date(q.get('from', str(today())))
    b = parse_date(q.get('to', str(today())))
    if a > b or (b - a).days > 366 or a.year < 2000 or b.year > 2099:
        raise Problem()
    return a, b, day_start(a) * 1000000, day_start(b + dt.timedelta(days=1)) * 1000000


_EVENTS_VISIBLE_SQL = """(
    (
        p.id IS NOT NULL
        AND COALESCE(p.reference, '') <> '__unknown__'
        AND (em.minor_code IS NULL OR em.minor_code <> 76)
    )
    OR (
        e.person_id = '__unknown__'
        AND p.reference = '__unknown__'
        AND e.state = 'recorded'
        AND e.note IN ('Noma''lum shaxs kirdi', 'Noma''lum shaxs chiqdi')
        AND (em.minor_code IS NULL OR em.minor_code <> 76)
    )
    OR (
        e.person_id IS NULL
        AND e.state = 'recorded'
        AND e.note LIKE ?
        AND (em.minor_code IS NULL OR em.minor_code <> 76)
    )
)"""


def events_list(d, q, limit=200, offset=0):
    a, b, st, en = date_range(q)
    cat = q.get('category', 'all')
    state = q.get('state', 'all')
    where = ['e.created_at>=?', 'e.created_at<?', _EVENTS_VISIBLE_SQL]
    args = [st, en, 'Domofon orqali eshik ochildi%']
    if cat != 'all':
        if cat not in CATEGORIES:
            raise Problem()
        where.append('p.category=?')
        args.append(cat)
    if state != 'all':
        if state not in ('recorded', 'review', 'resolved', 'denied'):
            raise Problem()
        where.append('e.state=?')
        args.append(state)
    direction = filter_query(q, 'direction', ('all', 'entry', 'exit'))
    if direction != 'all':
        where.append('e.direction=?')
        args.append(direction)
    search = val(q, 'q', 120)
    if search:
        clause, terms = search_clause(('p.full_name', 'p.reference', 'u.username', 'e.note'), search)
        where.append(clause)
        args.extend(terms)
    sql = (
        "SELECT e.*,COALESCE(p.full_name,'Noma''lum shaxs') AS full_name,"
        "COALESCE(p.category,'visitor') AS category,p.reference,"
        'CASE WHEN p.id IS NULL OR (p.photo_path IS NULL AND p.photo IS NULL) THEN 0 ELSE 1 END AS has_photo,'
        'CASE WHEN em.snapshot_path IS NULL AND em.snapshot IS NULL THEN 0 ELSE 1 END AS has_snapshot,'
        'u.username FROM events e '
        'LEFT JOIN people p ON e.person_id=p.id '
        'JOIN users u ON e.created_by=u.id '
        'LEFT JOIN event_meta em ON em.event_id=e.id '
        'WHERE ' + ' AND '.join(where) + ' ORDER BY e.created_at DESC,e.id DESC LIMIT ? OFFSET ?'
    )
    return d.all(sql, (*args, limit, offset)), str(a), str(b), cat, state


def dashboard(d):
    begin = day_start(today()) * 1000000
    end = day_start(today() + dt.timedelta(days=1)) * 1000000
    e = d.all('SELECT direction,COUNT(*) AS n FROM events WHERE state=? AND created_at>=? AND created_at<? GROUP BY direction', ('recorded', begin, end))
    counts = {x['direction']: x['n'] for x in e}
    prs = d.all('''SELECT p.category,COUNT(*) AS n FROM people p JOIN events e ON e.person_id=p.id WHERE e.state='recorded' AND e.direction='entry' AND NOT EXISTS (SELECT 1 FROM events z WHERE z.person_id=e.person_id AND z.state='recorded' AND (z.created_at>e.created_at OR (z.created_at=e.created_at AND z.id>e.id))) GROUP BY p.category''')
    groups = {k: 0 for k in CATEGORIES}
    groups.update({x['category']: x['n'] for x in prs})
    present = sum(groups.values())
    review = d.one("SELECT COUNT(*) AS n FROM events WHERE state='review'")['n']
    latest = d.all('''SELECT e.*,COALESCE(p.full_name,'Noma''lum shaxs') AS full_name,
                       COALESCE(p.category,'visitor') AS category,p.reference,
                       CASE WHEN p.id IS NULL OR (p.photo_path IS NULL AND p.photo IS NULL) THEN 0 ELSE 1 END AS has_photo,
                       CASE WHEN em.snapshot_path IS NULL AND em.snapshot IS NULL THEN 0 ELSE 1 END AS has_snapshot
                       FROM events e LEFT JOIN people p ON e.person_id=p.id
                       LEFT JOIN event_meta em ON em.event_id=e.id
                       ORDER BY e.created_at DESC,e.id DESC LIMIT 5''')
    pending = d.all("SELECT e.*,COALESCE(p.full_name,'Noma''lum shaxs') AS full_name FROM events e LEFT JOIN people p ON e.person_id=p.id WHERE e.state='review' ORDER BY e.created_at DESC,e.id DESC LIMIT 5")
    devices = d.one('SELECT COUNT(*) AS n FROM devices')['n']
    r = d.all("SELECT created_at,direction FROM events WHERE state='recorded' AND created_at>=? AND created_at<?", (begin, end))
    hourly = [[0, 0] for _ in range(24)]
    for e in r:
        hourly[dt.datetime.fromtimestamp(e['created_at'] / 1000000, TZ).hour][0 if e['direction'] == 'entry' else 1] += 1
    maxv = max(1, *[v for pair in hourly for v in pair])
    chart = [(str(i).zfill(2), int(a / maxv * 100), int(b / maxv * 100), a, b) for i, (a, b) in enumerate(hourly)]
    return dict(counts=counts, groups=groups, present=present, review=review, latest=latest, pending=pending, devices=devices, chart=chart, updated=display(now()))


def equipment_page(d, lang, user, csrf, method, q, f):
    can = user['role'] in ('admin', 'operator')
    admin = user['role'] == 'admin'
    base = """SELECT v.*,COALESCE(m.manufacturer,'') AS manufacturer,
        COALESCE(m.serial,'') AS serial,COALESCE(m.location,'') AS location,
        COALESCE(m.ip,'') AS ip,COALESCE(m.port,0) AS port,
        COALESCE(m.position,0) AS position
        FROM devices v LEFT JOIN device_details m ON m.device_id=v.id"""

    def get_device(eid):
        row = d.one(base + ' WHERE v.id=?', (identifier(eid),))
        if not row:
            raise Problem('not_found', 404)
        return row

    if method == 'GET' and 'info' in q:
        row = get_device(q['info'])
        credentials = d.one(
            'SELECT username,password FROM device_details WHERE device_id=?',
            (row['id'],),
        )
        data = {
            'id': row['id'],
            'label': row['label'],
            'model': row['model'],
            'manufacturer': row['manufacturer'],
            'serial': row['serial'] if can else None,
            'location': row['location'],
            'ip': row['ip'] if can else None,
            'port': row['port'] if can else None,
            'position': row['position'],
            'note': row['note'],
            'username': credentials['username'] if admin else None,
            'password': credentials['password'] if admin else None,
        }
        return resp(
            200, json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8',
            [('Cache-Control', 'no-store'), ('Pragma', 'no-cache')],
        )

    if method == 'POST':
        require(user, ('admin', 'operator'))
        op = f.get('op', 'save')
        eid = f.get('id', '')
        if op == 'delete':
            require(user, ('admin',))
            item = get_device(eid)
            d.write('UPDATE event_meta SET device_id=NULL WHERE device_id=?', (item['id'],))
            d.write('DELETE FROM device_details WHERE device_id=?', (item['id'],))
            if not d.write('DELETE FROM devices WHERE id=?', (item['id'],)):
                raise Problem('not_found', 404)
            audit(d, user, 'device.delete', item['id'])
            return redirect('/equipment')
        if op != 'save':
            raise Problem()
        raw_position = f.get('position', '0')
        if raw_position not in ('1', '-1', '0'):
            raise Problem()
        position = int(raw_position)
        fields = (val(f, 'label', 160, True), val(f, 'model', 160), val(f, 'note', 500), now())
        item = get_device(eid) if eid else None
        meta = [val(f, k, 160) for k in ('manufacturer', 'serial', 'location')]
        if admin:
            username = val(f, 'username', 160) or None
            new_password = val(f, 'password', 256) or None
            old_credentials = d.one(
                'SELECT password FROM device_details WHERE device_id=?',
                (eid,),
            ) if item else None
            password = new_password or (old_credentials['password'] if old_credentials else None)
        elif item:
            old_credentials = d.one(
                'SELECT username,password FROM device_details WHERE device_id=?',
                (eid,),
            )
            username, password = old_credentials['username'], old_credentials['password']
        else:
            username = password = None
        ip = val(f, 'ip', 15)
        raw_port = val(f, 'port', 5)
        if admin:
            if ip or raw_port:
                try:
                    if not raw_port.isascii() or not raw_port.isdigit():
                        raise ValueError()
                    ip, port = inventory.endpoint(ip, int(raw_port))
                except ValueError:
                    raise Problem('endpoint_invalid')
            else:
                ip, port = '', 0
        else:
            ip, port = (item['ip'], item['port']) if item else ('', 0)
        if eid:
            d.write('UPDATE devices SET label=?,model=?,note=?,updated_at=? WHERE id=?', (*fields, eid))
            audit(d, user, 'device.edit', eid)
        else:
            eid = uid()
            d.write('INSERT INTO devices (id,label,model,note,updated_at) VALUES (?,?,?,?,?)', (eid, *fields))
            d.write('INSERT INTO device_details (device_id) VALUES (?)', (eid,))
            audit(d, user, 'device.create', eid)
        d.write('''UPDATE device_details
                   SET manufacturer=?,serial=?,location=?,ip=?,port=?,position=?,username=?,password=?
                   WHERE device_id=?''', (*meta, ip, port, position, username, password, eid))
        return redirect('/equipment?detail=' + eid)

    pg = page_num(q)
    search = val(q, 'q', 120)
    where = []
    args = []
    if search:
        cols = ['v.label', 'v.model', 'm.manufacturer', 'm.location']
        if can:
            cols += ['m.ip', 'm.serial']
        clause, terms = search_clause(cols, search)
        where.append(clause)
        args.extend(terms)
    condition = ' WHERE ' + ' AND '.join(where) if where else ''
    rows = d.all(base + condition + ' ORDER BY v.label,v.id LIMIT 201 OFFSET ?', (*args, (pg - 1) * 200))
    edit = get_device(q['edit']) if can and 'edit' in q else None
    if edit and admin:
        credentials = d.one(
            'SELECT username,password FROM device_details WHERE device_id=?',
            (edit['id'],),
        )
        edit['username'] = credentials['username']
        edit['has_device_password'] = bool(credentials['password'])
    detail = get_device(q['detail']) if 'detail' in q else None
    return view(lang, user, csrf, 'equipment', 'equipment.html', rows=rows[:200], more=len(rows) > 200, pg=pg, can=can, admin=admin, edit=edit, detail=detail, search=search, extra=query_extra(q=search), show_form=can and ('add' in q or edit is not None))


def handle(env):
    path = env.get('PATH_INFO', '/')
    method = env.get('REQUEST_METHOD', 'GET')
    lang = get_cookie(env, 'mgsa_lang')
    lang = lang if lang in LOCALES else 'ru'
    if method not in ('GET', 'POST'):
        return resp(405, 'Method not allowed', 'text/plain; charset=utf-8')
    host = env.get('HTTP_HOST', '').split(':', 1)[0].lower()
    allowed = {'localhost', '127.0.0.1', os.environ.get('MGSA_HOST', 'localhost').lower()}
    if host not in allowed:
        return resp(400, 'Bad host', 'text/plain; charset=utf-8')
    if path == '/health/live' and method == 'GET':
        return resp(200, '{"status":"ok"}', 'application/json')
    if path == '/health/ready' and method == 'GET':
        ok = ready()
        return resp(200 if ok else 503, '{"status":"ready"}' if ok else '{"status":"unavailable"}', 'application/json')
    if path in ('/static/style.css', '/static/app.js') and method == 'GET':
        return resp(
            200, (ROOT / path[1:]).read_bytes(),
            'text/css; charset=utf-8' if path.endswith('.css') else 'text/javascript; charset=utf-8',
            [('Cache-Control', 'public, max-age=31536000, immutable')],
        )
    q = parse_fields(env.get('QUERY_STRING', ''))
    f = {}
    if path == '/lang' and method == 'GET':
        l = q.get('l', 'ru')
        return redirect('/', [ck('mgsa_lang', l if l in LOCALES else 'ru', 31536000)])
    if method == 'POST':
        try:
            n = int(env.get('CONTENT_LENGTH') or 0)
        except ValueError:
            raise Problem()
        if n < 1 or n > MAX_BODY:
            raise Problem('bad_input', 413)
        if env.get('CONTENT_TYPE', '').split(';', 1)[0] != 'application/x-www-form-urlencoded':
            raise Problem('bad_input', 415)
        try:
            f = parse_fields(env['wsgi.input'].read(n).decode('utf-8', 'strict'))
        except UnicodeError:
            raise Problem()
    with database() as d:
        ensure_system_records(d)
        user = auth(d, env)
        if path == '/login/token':
            if method != 'GET':
                return resp(405, 'Method not allowed', 'text/plain; charset=utf-8')
            if user:
                return resp(200, '{"status":"signed_in"}', 'application/json')
            if env.get('HTTP_SEC_FETCH_SITE') == 'cross-site':
                return resp(403, '{"status":"rejected"}', 'application/json')
            state = read_login_cookie(get_cookie(env, LOGIN_COOKIE))
            heads = []
            if not state:
                if q.get('verify') == '1':
                    return resp(409, '{"status":"cookie_blocked"}', 'application/json')
                signed = issue_login_cookie()
                state = read_login_cookie(signed)
                heads.append(ck(LOGIN_COOKIE, signed, LOGIN_TTL))
                result = 'renewed'
            else:
                result = 'ok'
                if now() - state['issued'] >= LOGIN_TTL // 2:
                    signed = issue_login_cookie(state['nonce'])
                    heads.append(ck(LOGIN_COOKIE, signed, LOGIN_TTL))
                    result = 'renewed'
            return resp(200, json.dumps({'status': result, 'csrf': state['csrf']}), 'application/json', heads)
        if path == '/login':
            if user:
                return redirect('/')
            state = read_login_cookie(get_cookie(env, LOGIN_COOKIE))
            retry = q.get('retry') == '1'
            if method == 'GET':
                if not state:
                    if q.get('init') == '1':
                        s, b, h = view(lang, None, '', 'login', 'login.html', message='cookie_blocked', cookie_blocked=True)
                        return 409, b, h
                    signed = issue_login_cookie()
                    return redirect('/login?init=1' + ('&retry=1' if retry else ''), [ck(LOGIN_COOKIE, signed, LOGIN_TTL), ck('mgsa_login', '', 0)])
                heads = []
                if now() - state['issued'] >= LOGIN_TTL // 2:
                    signed = issue_login_cookie(state['nonce'])
                    heads.append(ck(LOGIN_COOKIE, signed, LOGIN_TTL))
                s, b, h = view(lang, None, state['csrf'], 'login', 'login.html', message='csrf_refreshed' if retry else '', cookie_blocked=False)
                return s, b, h + heads
            if not state:
                LOG.warning('Login form rejected: pre-session absent or expired')
                return redirect('/login?retry=1')
            if not hmac.compare_digest(state['csrf'].encode(), f.get('csrf', '').encode()):
                LOG.warning('Login form rejected: CSRF token mismatch')
                s, b, h = view(lang, None, state['csrf'], 'login', 'login.html', message='csrf_refreshed', cookie_blocked=False)
                return 403, b, h
            origin = env.get('HTTP_ORIGIN', '')
            if env.get('HTTP_SEC_FETCH_SITE') == 'cross-site' or (origin and origin.lower() != ('https://' + env.get('HTTP_HOST', '')).lower()):
                LOG.warning('Login form rejected: origin check (opaque=%s, cross-site=%s)', origin == 'null', env.get('HTTP_SEC_FETCH_SITE') == 'cross-site')
                s, b, h = view(lang, None, state['csrf'], 'login', 'login.html', message='csrf_refreshed', cookie_blocked=False)
                return 403, b, h
            name = val(f, 'username', 32).lower()
            pw = f.get('password', '')
            ip = env.get('REMOTE_ADDR', '')
            ts = now()
            keys = [digest('u:' + name), digest('ip:' + ip)]
            d.lock('login_attempts')
            d.write('DELETE FROM login_attempts WHERE created_at<?', (ts - 900,))
            limited = any(d.one('SELECT COUNT(*) AS n FROM login_attempts WHERE key_hash=?', (k,))['n'] >= limit for k, limit in zip(keys, (6, 30)))
            if not limited:
                for k in keys:
                    d.write('INSERT INTO login_attempts VALUES (?,?,?)', (uid(), k, ts))
            u = d.one('SELECT * FROM users WHERE username=? AND active=1', (name,)) if USERNAME.fullmatch(name) else None
            ok = False if limited else verify(pw, u['password_hash'] if u else DUMMY)
            if not ok or not u:
                s, b, h = view(lang, None, state['csrf'], 'login', 'login.html', message='invalid_login', cookie_blocked=False)
                return 429 if limited else 401, b, h
            d.write('DELETE FROM login_attempts WHERE key_hash=?', (keys[0],))
            d.write('DELETE FROM sessions WHERE expires<?', (ts,))
            tok = token()
            d.write('INSERT INTO sessions VALUES (?,?,?,?)', (digest(tok), u['id'], token(), ts + 8 * 3600))
            d.audit(u['id'], 'login')
            return redirect('/', [ck(COOKIE, tok, 8 * 3600), ck(LOGIN_COOKIE, '', 0), ck('mgsa_login', '', 0)])
        if not user:
            return redirect('/login') if method == 'GET' else resp(401, 'Authentication required', 'text/plain; charset=utf-8')
        csrf = user['csrf']
        if method == 'POST' and not hmac.compare_digest(csrf.encode(), f.get('csrf', '').encode()):
            return note_page(lang, user, csrf, 'monitor', 'csrf_error', 403)
        try:
            if path == '/logout' and method == 'POST':
                d.write('DELETE FROM sessions WHERE token_hash=?', (user['token_hash'],))
                audit(d, user, 'logout')
                return redirect('/login', [ck(COOKIE, '', 0)])
            if path == '/' and method == 'GET':
                return view(lang, user, csrf, 'monitor', 'dashboard.html', **dashboard(d))
            if path.startswith('/photo/') and method == 'GET':
                p = d.one('SELECT photo_path,photo FROM people WHERE id=?', (identifier(path[7:]),))
                if not p:
                    return resp(404, b'')
                photo = read_profile_photo(p['photo_path'])
                if photo is None and p['photo'] is not None:
                    photo = bytes(p['photo'])
                if photo is None:
                    return resp(
                        200, (ROOT / 'static' / 'avatar.svg').read_bytes(),
                        'image/svg+xml; charset=utf-8',
                        [('Cache-Control', 'private, no-store')],
                    )
                return resp(200, photo, 'image/jpeg', [('Cache-Control', 'private, no-store')])
            if path.startswith('/snapshot/') and method == 'GET':
                m = d.one('SELECT snapshot_path,snapshot FROM event_meta WHERE event_id=?', (identifier(path[10:]),))
                if not m:
                    return resp(404, b'')
                photo = read_event_snapshot(m['snapshot_path'])
                if photo is None and m['snapshot'] is not None:
                    photo = bytes(m['snapshot'])
                if photo is None:
                    return resp(404, b'')
                return resp(200, photo, 'image/jpeg', [('Cache-Control', 'private, no-store')])

            if path == '/events/latest-review' and method == 'GET':
                require(user, ('admin', 'operator'))
                row = d.one(
                    """                    SELECT e.id, e.person_id, e.direction, e.note, e.created_at,
                           COALESCE(p.full_name,'Noma''lum shaxs') AS full_name,
                           p.reference, em.temperature,
                              v.label AS device_label,
                           CASE WHEN p.id IS NULL OR (p.photo_path IS NULL AND p.photo IS NULL) THEN 0 ELSE 1 END AS has_photo,
                              CASE WHEN em.snapshot_path IS NULL AND em.snapshot IS NULL THEN 0 ELSE 1 END AS has_snapshot
                       FROM events e
                    LEFT JOIN people p ON e.person_id = p.id
                       LEFT JOIN event_meta em ON em.event_id = e.id
                       LEFT JOIN devices v ON v.id = em.device_id
                    WHERE e.state = 'review'
                      AND p.id IS NOT NULL
                      AND COALESCE(p.reference, '') <> '__unknown__'
                      AND (em.minor_code IS NULL OR em.minor_code <> 76)
                       ORDER BY e.created_at DESC, e.id DESC
                       LIMIT 1"""
                )
                if not row:
                    return resp(200, '{"found":false}', 'application/json')
                payload = {
                    'found': True,
                    'id': row['id'],
                    'person_id': row['person_id'],
                    'reference': row['reference'],
                    'full_name': row['full_name'],
                    'direction': row['direction'],
                    'note': row['note'],
                    'time': display(row['created_at']),
                    'temperature': row['temperature'],
                    'terminal_name': row['device_label'] or row['note'].partition(':')[0] or 'Noma’lum terminal',
                    'has_snapshot': bool(row['has_snapshot']),
                    'snapshot_url': f"/snapshot/{row['id']}" if row['person_id'] is None and row['has_snapshot'] else "",
                    'photo_url': f"/photo/{row['person_id']}" if row['person_id'] is not None and row['has_photo'] else "",
                }
                return resp(200, json.dumps(payload), 'application/json')

            if path == '/events/latest-state' and method == 'GET':
                last = d.one(
                    f"""SELECT e.id, e.direction, e.state, e.created_at,
                              COALESCE(p.full_name,'Noma''lum shaxs') AS full_name
                       FROM events e
                       LEFT JOIN people p ON e.person_id = p.id
                       LEFT JOIN event_meta em ON em.event_id = e.id
                       WHERE {_EVENTS_VISIBLE_SQL}
                       ORDER BY e.created_at DESC, e.id DESC
                       LIMIT 1""",
                    ('Domofon orqali eshik ochildi%',),
                )
                if not last:
                    return resp(200, '{"found":false}', 'application/json')
                payload = {
                    'found': True,
                    'id': last['id'],
                    'full_name': last['full_name'],
                    'direction': last['direction'],
                    'state': last['state'],
                    'time': display(last['created_at']),
                }
                return resp(200, json.dumps(payload), 'application/json')

            if path == '/events/rows':
                if method != 'GET':
                    return resp(405, 'Method not allowed', 'text/plain; charset=utf-8')
                pg = page_num(q)
                rows, _, _, _, _ = events_list(d, q, 201, (pg - 1) * 200)
                body = TEMPLATES.get_template('event_rows.html').render(
                    t=LOCALES[lang].get,
                    csrf=csrf,
                    display=display,
                    rows=rows[:200],
                    can=user['role'] in ('admin', 'operator'),
                )
                return resp(
                    200, body, 'text/html; charset=utf-8',
                    [('Cache-Control', 'private, no-store')],
                )

            if path in ['/people/' + c for c in CATEGORIES]:
                cat = path.split('/')[-1]
                can = user['role'] in ('admin', 'operator')
                if method == 'POST':
                    require(user, ('admin', 'operator'))
                    op = f.get('op', 'save')
                    if op == 'restore':
                        pid = identifier(f.get('id', ''))
                        p = get_person(d, pid)
                        if p['category'] != cat:
                            raise Problem('not_found', 404)
                        d.write('UPDATE people SET active=1,updated_at=? WHERE id=?', (now(), pid))
                        row = d.one('SELECT full_name, reference, photo, photo_path FROM people WHERE id=?', (pid,))
                        if row and row.get('reference'):
                            photo = read_profile_photo(row['photo_path'])
                            if photo is None and row['photo'] is not None:
                                photo = bytes(row['photo'])
                            _sync_hikvision_person(row['reference'], row['full_name'], photo)
                        audit(d, user, 'person.restore', pid)
                        return redirect(path)
                    if op == 'archive':
                        pid = identifier(f.get('id', ''))
                        p = get_person(d, pid)
                        if p['category'] != cat:
                            raise Problem('not_found', 404)
                        d.write('UPDATE people SET active=0,updated_at=? WHERE id=?', (now(), pid))
                        d.write('UPDATE permits SET revoked=1 WHERE person_id=? AND revoked=0', (pid,))
                        if p.get('reference'):
                            _delete_hikvision_person(p['reference'])
                        audit(d, user, 'person.archive', pid)
                        return redirect(path)
                    if op == 'delete':
                        pid = identifier(f.get('id', ''))
                        p = get_person(d, pid)
                        if p['category'] != cat or p.get('reference') == '__unknown__':
                            raise Problem('not_found', 404)
                        if p.get('reference'):
                            _delete_hikvision_person(p['reference'])
                        d.write('DELETE FROM event_meta WHERE event_id IN (SELECT id FROM events WHERE person_id=?)', (pid,))
                        d.write('DELETE FROM events WHERE person_id=?', (pid,))
                        d.write('DELETE FROM permits WHERE person_id=?', (pid,))
                        d.write('DELETE FROM people WHERE id=?', (pid,))
                        audit(d, user, 'person.delete', pid)
                        return redirect(path)
                    if op != 'save':
                        raise Problem()
                    pid = f.get('id', '')
                    new_cat = f.get('category', cat)
                    if new_cat not in CATEGORIES:
                        raise Problem()
                    fields = (val(f, 'full_name', 200, True), val(f, 'department', 200), val(f, 'rank', 100), val(f, 'position', 200), val(f, 'reference', 80))
                    ph = photo_data(f)
                    ts = now()
                    if pid:
                        p = get_person(d, pid)
                        if p['category'] != cat:
                            raise Problem('not_found', 404)
                        old_reference = p['reference']
                        current_photo = d.one(
                            'SELECT photo,photo_path FROM people WHERE id=?',
                            (pid,),
                        )
                        d.write('UPDATE people SET category=?,full_name=?,department=?,rank=?,position=?,reference=?,updated_at=? WHERE id=?', (new_cat, *fields, ts, pid))
                        path = current_photo['photo_path']
                        saved_photo = bytes(current_photo['photo']) if current_photo['photo'] is not None else None
                        if f.get('remove_photo') == '1' and not path:
                            d.write('UPDATE people SET photo=NULL,photo_path=NULL WHERE id=?', (pid,))
                        elif not profile_photo_exists(path):
                            if saved_photo is not None:
                                target_path = path if is_safe_profile_photo_path(path) else None
                                path, _ = store_first_profile_photo(
                                    pid, old_reference or fields[4], saved_photo,
                                    relative_path=target_path,
                                )
                                d.write('UPDATE people SET photo_path=? WHERE id=?', (path, pid))
                            elif ph is not None:
                                target_path = path if is_safe_profile_photo_path(path) else None
                                path, _ = store_first_profile_photo(
                                    pid, fields[4], ph, relative_path=target_path,
                                )
                                d.write('UPDATE people SET photo=?,photo_path=? WHERE id=?', (ph, path, pid))
                        audit(d, user, 'person.edit', pid)
                    else:
                        old_reference = ''
                        pid = uid()
                        photo_path = None
                        if ph is not None:
                            photo_path, _ = store_first_profile_photo(pid, fields[4], ph)
                        d.write(
                            'INSERT INTO people '
                            '(id,category,full_name,department,rank,position,reference,active,photo,photo_path,created_at,updated_at) '
                            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                            (pid, new_cat, *fields, 1, ph, photo_path, ts, ts),
                        )
                        audit(d, user, 'person.create', pid)
                    ref = fields[4]
                    if old_reference and old_reference != ref:
                        _delete_hikvision_person(old_reference)
                    if ref:
                        _sync_hikvision_person(ref, fields[0], ph)
                    return redirect('/people/' + new_cat)
                search = val(q, 'q', 120)
                pg = page_num(q)
                active = filter_query(q, 'active', ('all', 'active', 'inactive'))
                where = ["category=?", "COALESCE(reference, '') <> '__unknown__'"]
                args = [cat]
                if active != 'all':
                    where.append('active=?')
                    args.append(1 if active == 'active' else 0)
                if search:
                    clause, terms = search_clause(('full_name', 'department', 'rank', 'position', 'reference'), search)
                    where.append(clause)
                    args.extend(terms)
                rows = d.all('SELECT id,full_name,department,rank,position,reference,active,CASE WHEN photo IS NULL AND photo_path IS NULL THEN 0 ELSE 1 END AS has_photo FROM people WHERE ' + ' AND '.join(where) + ' ORDER BY active DESC,full_name,id LIMIT 201 OFFSET ?', (*args, (pg - 1) * 200))
                editing = None
                if can and 'edit' in q:
                    editing = d.one('SELECT id,category,full_name,department,rank,position,reference,photo_path,CASE WHEN photo IS NULL AND photo_path IS NULL THEN 0 ELSE 1 END AS has_photo FROM people WHERE id=? AND category=?', (identifier(q['edit']), cat))
                    if not editing:
                        raise Problem('not_found', 404)
                    editing['can_remove_photo'] = editing['photo_path'] is None
                return view(lang, user, csrf, cat, 'people.html', rows=rows[:200], more=len(rows) > 200, pg=pg, search=search, active=active, extra=query_extra(q=search, active=active), editing=editing, can=can, category=cat, path=path, show_form=can and ('add' in q or editing is not None))

            if path == '/permits':
                can = user['role'] in ('admin', 'operator')
                if method == 'POST':
                    require(user, ('admin', 'operator'))
                    if f.get('op') == 'revoke':
                        rid = identifier(f.get('id', ''))
                        n = d.write('UPDATE permits SET revoked=1 WHERE id=? AND revoked=0', (rid,))
                        if not n:
                            raise Problem('not_found', 404)
                        audit(d, user, 'permit.revoke', rid)
                    elif f.get('op') == 'create':
                        p = get_person(d, val(f, 'person_id', 32, True))
                        a = parse_date(f.get('starts_on'))
                        b = parse_date(f.get('ends_on'))
                        if not p['active'] or b < a or (b - a).days > 730 or a.year < 2000 or b.year > 2099:
                            raise Problem()
                        rid = uid()
                        d.write('INSERT INTO permits VALUES (?,?,?,?,?,?,?,?)', (rid, p['id'], str(a), str(b), val(f, 'reason', 500, True), 0, user['id'], now()))
                        audit(d, user, 'permit.create', rid)
                    else:
                        raise Problem()
                    return redirect(path)
                pg = page_num(q)
                search = val(q, 'q', 120)
                cat = filter_query(q, 'category', ('all', *CATEGORIES))
                state = filter_query(q, 'state', ('all', 'valid', 'future', 'expired', 'revoked'))
                where = ['1=1']
                args = []
                if cat != 'all':
                    where.append('p.category=?')
                    args.append(cat)
                if state == 'revoked':
                    where.append('a.revoked=1')
                elif state != 'all':
                    where.append('a.revoked=0')
                    day = str(today())
                    if state == 'valid':
                        where.extend(['a.starts_on<=?', 'a.ends_on>=?'])
                        args.extend([day, day])
                    elif state == 'future':
                        where.append('a.starts_on>?')
                        args.append(day)
                    elif state == 'expired':
                        where.append('a.ends_on<?')
                        args.append(day)
                if search:
                    clause, terms = search_clause(('p.full_name', 'p.reference', 'a.reason'), search)
                    where.append(clause)
                    args.extend(terms)
                rows = d.all('SELECT a.*,p.full_name,p.category FROM permits a JOIN people p ON a.person_id=p.id WHERE ' + ' AND '.join(where) + ' ORDER BY a.created_at DESC,a.id DESC LIMIT 201 OFFSET ?', (*args, (pg - 1) * 200))
                for r in rows:
                    r['state'] = permit_status(r)
                return view(lang, user, csrf, 'permits', 'permits.html', rows=rows[:200], more=len(rows) > 200, pg=pg, can=can, persons=selection(d) if can else [], today=str(today()), search=search, cat=cat, state=state, categories=CATEGORIES, extra=query_extra(q=search, category=cat, state=state))

            if path == '/events':
                can = user['role'] in ('admin', 'operator')
                if method == 'POST':
                    require(user, ('admin', 'operator'))
                    if f.get('op') == 'resolve':
                        eid = identifier(f.get('id', ''))
                        note = val(f, 'review_note', 500)
                        decision = f.get('decision', '')
                        if decision not in ('approve', 'deny'):
                            raise Problem()
                        review_row = d.one(
                            """SELECT e.state,e.direction,e.person_id,p.reference FROM events e
                               LEFT JOIN people p ON p.id=e.person_id
                               WHERE e.id=? FOR UPDATE OF e""",
                            (eid,),
                        )
                        if not review_row:
                            raise Problem('not_found', 404)
                        if review_row['state'] != 'review':
                            raise Problem('review_already_handled', 409)

                        if decision == 'deny':
                            new_state = 'denied'
                            note = 'Admin tomonidan ruxsat etilmadi'
                        elif review_row['person_id'] is None or review_row['reference'] == '__unknown__':
                            meta = d.one(
                                """SELECT em.device_id,m.ip,m.port,m.username,m.password
                                   FROM event_meta em
                                   LEFT JOIN device_details m ON m.device_id=em.device_id
                                   WHERE em.event_id=?""",
                                (eid,),
                            )
                            env_prefix = 'HIK_EXIT' if review_row['direction'] == 'exit' else 'HIK_ENTRY'
                            target_ip = (meta['ip'] if meta else '') or os.environ.get(f'{env_prefix}_IP', '')
                            target_port = meta['port'] if meta and meta['port'] else os.environ.get(f'{env_prefix}_PORT', '80')
                            username = (meta['username'] if meta else None) or os.environ.get('HIK_USER', '')
                            password = (meta['password'] if meta else None) or os.environ.get('HIK_PASSWORD', '')
                            try:
                                target_port = int(target_port)
                            except (TypeError, ValueError):
                                LOG.error('Door approval failed for event %s: invalid terminal port', eid)
                                raise Problem('door_config_missing', 503)
                            if not target_ip or not username or not password:
                                LOG.error('Door approval failed for event %s: terminal configuration is incomplete', eid)
                                raise Problem('door_config_missing', 503)
                            try:
                                _register_door_open_suppression(target_ip, target_port, eid)
                            except Exception as e:
                                LOG.error(
                                    'Door-open suppression could not be registered for event %s: %s: %s',
                                    eid, type(e).__name__, e,
                                )
                                raise Problem('door_open_failed', 503)
                            try:
                                opened, status, detail = hikvision.open_door(
                                    target_ip, target_port, door_id=1,
                                    username=username, password=password,
                                )
                            except Exception as e:
                                _clear_door_open_suppression(target_ip, target_port, eid)
                                LOG.error('Door open request failed for event %s: %s: %s', eid, type(e).__name__, e)
                                raise Problem('door_open_failed', 502)
                            if not opened:
                                _clear_door_open_suppression(target_ip, target_port, eid)
                                LOG.error('Door open request failed for event %s: HTTP %s %s', eid, status, detail)
                                raise Problem('door_open_failed', 502)
                            new_state = 'recorded'
                            note = 'Admin tomonidan ruxsat etildi (eshik ochildi)'
                        else:
                            new_state = 'resolved'
                            note = note or 'Admin tomonidan ko‘rib chiqildi'

                        n = d.write(
                            """UPDATE events SET state=?,reviewed_by=?,reviewed_at=?,review_note=?
                               WHERE id=? AND state='review'""",
                            (new_state, user['id'], now(), note, eid),
                        )
                        if not n:
                            raise Problem('review_already_handled', 409)
                        audit(d, user, 'event.review', eid)
                    elif f.get('op') == 'create':
                        p = get_person(d, val(f, 'person_id', 32, True))
                        direction = f.get('direction')
                        state = f.get('state')
                        if direction not in ('entry', 'exit') or state not in ('recorded', 'review') or not p['active']:
                            raise Problem()
                        eid = uid()
                        d.write('INSERT INTO events (id,person_id,direction,state,note,created_at,created_by) VALUES (?,?,?,?,?,?,?)', (eid, p['id'], direction, state, val(f, 'note', 500), time.time_ns() // 1000, user['id']))
                        audit(d, user, 'event.record', eid)
                    else:
                        raise Problem()
                    return redirect(path)
                pg = page_num(q)
                rows, a, b, cat, state = events_list(d, q, 201, (pg - 1) * 200)
                return view(lang, user, csrf, 'events', 'events.html', rows=rows[:200], more=len(rows) > 200, pg=pg, can=can, persons=selection(d) if can else [], a=a, b=b, cat=cat, state=state, categories=CATEGORIES, direction=q.get('direction', 'all'), search=val(q, 'q', 120), extra=query_extra(**{'from': a, 'to': b, 'category': cat, 'state': state, 'direction': q.get('direction', 'all'), 'q': val(q, 'q', 120)}))

            if path == '/equipment':
                return equipment_page(d, lang, user, csrf, method, q, f)

            if path == '/reports' and method == 'GET':
                pg = page_num(q)
                fmt = q.get('format', '')
                rows, a, b, cat, state = events_list(d, q, 10001 if fmt else 201, 0 if fmt else (pg - 1) * 200)
                if fmt:
                    require(user, ('admin', 'operator'))
                    if len(rows) > 10000 or (fmt == 'pdf' and len(rows) > 2000):
                        raise Problem('report_limit', 400)
                    t = LOCALES[lang].get
                    headers = [t(k) for k in ('time', 'full_name', 'category', 'direction', 'status', 'source')]
                    status_map = {'recorded': 'Ruxsat etilgan', 'resolved': 'Ruxsat etilgan', 'denied': 'Rad etilgan', 'review': 'Kutilmoqda'}
                    data = [[display(r['created_at']), r['full_name'], t(r['category']), t(r['direction']), status_map.get(r['state'], r['state']), 'FR' if r['username'] == 'fr_system' else t('manual')] for r in rows]
                    if fmt == 'csv':
                        body = reports.csv_bytes(headers, data)
                        mime = 'text/csv; charset=utf-8'
                    elif fmt == 'xlsx':
                        body = reports.xlsx_bytes(headers, data)
                        mime = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
                    elif fmt == 'pdf':
                        body = reports.pdf_bytes(t('report_title'), headers, data)
                        mime = 'application/pdf'
                    else:
                        raise Problem()
                    audit(d, user, 'report.export', fmt)
                    return resp(200, body, mime, [('Content-Disposition', f'attachment; filename="mg-smart-access-report.{fmt}"')])
                return view(lang, user, csrf, 'reports', 'reports.html', rows=rows[:200], more=len(rows) > 200, pg=pg, a=a, b=b, cat=cat, state=state, categories=CATEGORIES, can=user['role'] in ('admin', 'operator'), direction=q.get('direction', 'all'), search=val(q, 'q', 120), extra=query_extra(**{'from': a, 'to': b, 'category': cat, 'state': state, 'direction': q.get('direction', 'all'), 'q': val(q, 'q', 120)}))

            if path == '/settings':
                if method == 'POST':
                    op = f.get('op')
                    if op == 'password':
                        current = d.one('SELECT password_hash FROM users WHERE id=?', (user['id'],))
                        pw = f.get('new_password', '')
                        if not valid_password(pw) or not verify(f.get('current_password', ''), current['password_hash']):
                            raise Problem('bad_input')
                        d.write('UPDATE users SET password_hash=? WHERE id=?', (password_hash(pw), user['id']))
                        d.write('DELETE FROM sessions WHERE user_id=?', (user['id'],))
                        audit(d, user, 'user.password', user['id'])
                        return redirect('/login', [ck(COOKIE, '', 0)])
                    require(user, ('admin',))
                    d.lock('users')
                    if op == 'create_user':
                        name = val(f, 'username', 32, True).lower()
                        role = f.get('role')
                        pw = f.get('password', '')
                        if not USERNAME.fullmatch(name) or role not in ROLES or not valid_password(pw):
                            raise Problem()
                        if d.one('SELECT id FROM users WHERE username=?', (name,)):
                            raise Problem('duplicate', 409)
                        rid = uid()
                        d.write('INSERT INTO users VALUES (?,?,?,?,?,?)', (rid, name, password_hash(pw), role, 1, now()))
                        audit(d, user, 'user.create', rid)
                    elif op == 'enable_user':
                        rid = identifier(f.get('id', ''))
                        n = d.write('UPDATE users SET active=1 WHERE id=? AND active=0', (rid,))
                        if not n:
                            raise Problem('not_found', 404)
                        audit(d, user, 'user.enable', rid)
                    elif op == 'disable_user':
                        rid = identifier(f.get('id', ''))
                        u = d.one('SELECT id,role,active FROM users WHERE id=?', (rid,))
                        if not u or rid == user['id']:
                            raise Problem()
                        if u['role'] == 'admin' and u['active'] and d.one("SELECT COUNT(*) AS n FROM users WHERE role='admin' AND active=1")['n'] <= 1:
                            raise Problem()
                        d.write('UPDATE users SET active=0 WHERE id=?', (rid,))
                        d.write('DELETE FROM sessions WHERE user_id=?', (rid,))
                        audit(d, user, 'user.disable', rid)
                    else:
                        raise Problem()
                    return redirect(path)
                rows = []
                aud = []
                pg = page_num(q)
                search = val(q, 'q', 120)
                if user['role'] == 'admin':
                    rows = d.all('SELECT id,username,role,active,created_at FROM users ORDER BY username LIMIT 200')
                    clause, terms = search_clause(('u.username', 'a.action', 'a.object_id'), search)
                    aud = d.all("SELECT a.*,COALESCE(u.username,'—') AS username FROM audit a LEFT JOIN users u ON u.id=a.actor_id WHERE " + clause + ' ORDER BY a.created_at DESC,a.id DESC LIMIT 201 OFFSET ?', (*terms, (pg - 1) * 200))
                return view(lang, user, csrf, 'settings', 'settings.html', rows=rows, aud=aud[:200], roles=ROLES, search=search, pg=pg, more=len(aud) > 200, extra=query_extra(q=search))
            return note_page(lang, user, csrf, 'monitor', 'not_found', 404)
        except Problem as p:
            d.conn.rollback()
            return note_page(lang, user, csrf, 'monitor', p.key, p.status)


def application(env, start_response):
    try:
        status, body, headers = handle(env)
    except Problem as e:
        status, body, headers = resp(e.status, LOCALES['ru'].get(e.key, e.key), 'text/plain; charset=utf-8')
    except Exception as e:
        LOG.error('Request failed: %s', type(e).__name__)
        status, body, headers = resp(503, 'Service unavailable', 'text/plain; charset=utf-8')
    from http import HTTPStatus
    if not any(name.lower() == 'cache-control' for name, _ in headers):
        headers.append(('Cache-Control', 'no-store'))
    headers.extend([
        ('Content-Length', str(len(body))),
        ('X-Content-Type-Options', 'nosniff'),
        ('X-Frame-Options', 'DENY'),
        ('Referrer-Policy', 'same-origin' if env.get('PATH_INFO') == '/login' else 'no-referrer'),
        ('Permissions-Policy', 'camera=(), microphone=(), geolocation=()'),
        ('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
        ('Strict-Transport-Security', 'max-age=31536000'),
    ])
    start_response(f'{status} {HTTPStatus(status).phrase}', headers)
    return [body]