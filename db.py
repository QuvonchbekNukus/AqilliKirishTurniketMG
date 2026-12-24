import contextlib, os, time, uuid

from config import load_env

load_env()
VERSION = '1.0.0-rc2'
SCHEMA_VERSION = 8

SCHEMA = '''
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','operator','viewer')), active INTEGER NOT NULL CHECK(active IN (0,1)), created_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), csrf TEXT NOT NULL, expires BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts (id TEXT PRIMARY KEY, key_hash TEXT NOT NULL, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_key_time ON login_attempts(key_hash,created_at);
CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, category TEXT NOT NULL CHECK(category IN ('military','civilian','visitor')), full_name TEXT NOT NULL, department TEXT NOT NULL, rank TEXT NOT NULL, position TEXT NOT NULL, reference TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)), photo BYTEA, photo_path TEXT DEFAULT NULL, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS people_category ON people(category,active,full_name);
CREATE TABLE IF NOT EXISTS permits (id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id), starts_on TEXT NOT NULL, ends_on TEXT NOT NULL, reason TEXT NOT NULL, revoked INTEGER NOT NULL CHECK(revoked IN (0,1)), created_by TEXT NOT NULL REFERENCES users(id), created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS permits_person ON permits(person_id,starts_on,ends_on);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, person_id TEXT REFERENCES people(id), direction TEXT NOT NULL CHECK(direction IN ('entry','exit')), state TEXT NOT NULL CHECK(state IN ('recorded','review','resolved','denied')), note TEXT NOT NULL, created_at BIGINT NOT NULL, created_by TEXT NOT NULL REFERENCES users(id), reviewed_by TEXT REFERENCES users(id), reviewed_at BIGINT, review_note TEXT);
CREATE INDEX IF NOT EXISTS events_time ON events(created_at,id);
CREATE INDEX IF NOT EXISTS events_person ON events(person_id,created_at,id);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, label TEXT NOT NULL, model TEXT NOT NULL, note TEXT NOT NULL, updated_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (id TEXT PRIMARY KEY, actor_id TEXT REFERENCES users(id), action TEXT NOT NULL, object_id TEXT NOT NULL, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_time ON audit(created_at,id);
CREATE TABLE IF NOT EXISTS device_details (device_id TEXT PRIMARY KEY REFERENCES devices(id), manufacturer TEXT NOT NULL DEFAULT '', serial TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '', port INTEGER NOT NULL DEFAULT 0 CHECK(port BETWEEN 0 AND 65535), position INTEGER NOT NULL DEFAULT 0 CHECK(position IN (1, -1, 0)), username TEXT DEFAULT NULL, password TEXT DEFAULT NULL);
CREATE TABLE IF NOT EXISTS event_meta (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    device_id TEXT REFERENCES devices(id),
    minor_code INTEGER,
    snapshot BYTEA,
    snapshot_path TEXT DEFAULT NULL,
    temperature DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS event_meta_device ON event_meta(device_id);
CREATE TABLE IF NOT EXISTS door_open_suppressions (
    ip TEXT NOT NULL,
    port INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    expires_at BIGINT NOT NULL,
    PRIMARY KEY (ip, port)
);
CREATE INDEX IF NOT EXISTS door_open_suppressions_expiry ON door_open_suppressions(expires_at);
'''


class DB:
    def __init__(self):
        import psycopg2
        from psycopg2.extras import RealDictCursor

        required = ('MGSA_DB', 'MGSA_DB_USER', 'MGSA_DB_PASS', 'MGSA_DB_HOST', 'MGSA_DB_PORT')
        missing = [key for key in required if key not in os.environ]
        if missing:
            raise RuntimeError('Missing PostgreSQL configuration: ' + ', '.join(missing))
        try:
            port = int(os.environ['MGSA_DB_PORT'])
        except ValueError as exc:
            raise RuntimeError('MGSA_DB_PORT must be an integer') from exc
        self.conn = psycopg2.connect(
            dbname=os.environ['MGSA_DB'],
            user=os.environ['MGSA_DB_USER'],
            password=os.environ['MGSA_DB_PASS'],
            host=os.environ['MGSA_DB_HOST'],
            port=port,
            connect_timeout=5,
            cursor_factory=RealDictCursor,
            options='-c statement_timeout=15000 -c lock_timeout=5000',
        )

    def execute(self, sql, params=()):
        c = self.conn.cursor()
        c.execute(sql.replace('?', '%s'), params)
        return c

    def one(self, sql, p=()):
        c = self.execute(sql, p)
        r = c.fetchone()
        c.close()
        return dict(r) if r else None

    def all(self, sql, p=()):
        c = self.execute(sql, p)
        rows = [dict(x) for x in c.fetchall()]
        c.close()
        return rows

    def write(self, sql, p=()):
        c = self.execute(sql, p)
        n = c.rowcount
        c.close()
        return n

    def audit(self, actor, action, obj=''):
        self.write('INSERT INTO audit VALUES (?,?,?,?,?)', (uid(), actor, action, obj, int(time.time())))

    def lock(self, table):
        # Serialize mutation / global login limiter across workers on PostgreSQL.
        if table not in ('users', 'people', 'login_attempts'):
            raise ValueError('invalid lock')
        self.write('LOCK TABLE ' + table + ' IN SHARE ROW EXCLUSIVE MODE')


@contextlib.contextmanager
def database():
    d = DB()
    try:
        yield d
        d.conn.commit()
    except BaseException:
        d.conn.rollback()
        raise
    finally:
        d.conn.close()


def uid():
    return uuid.uuid4().hex


def ensure_system_records(d):
    sys_user = d.one('SELECT id FROM users WHERE username=?', ('fr_system',))
    if not sys_user:
        d.lock('users')
        sys_user = d.one('SELECT id FROM users WHERE username=?', ('fr_system',))
        if not sys_user:
            from security import password_hash, token
            d.write(
                'INSERT INTO users VALUES (?,?,?,?,?,?)',
                (uid(), 'fr_system', password_hash(token()), 'operator', 0, int(time.time())),
            )
            sys_user = d.one('SELECT id FROM users WHERE username=?', ('fr_system',))

    return sys_user['id']


def init_db():
    with database() as d:
        for sql in SCHEMA.split(';'):
            if sql.strip():
                d.write(sql)
        v = d.one('SELECT MAX(version) AS v FROM schema_version')['v']
        if v is None:
            _migrate_postgres_devices(d)
            _migrate_postgres_device_credentials(d)
            d.write('INSERT INTO schema_version VALUES (?)', (SCHEMA_VERSION,))
            v = SCHEMA_VERSION
        elif v == 1:
            d.write('ALTER TABLE events DROP CONSTRAINT IF EXISTS events_state_check')
            d.write("ALTER TABLE events ADD CONSTRAINT events_state_check CHECK(state IN ('recorded','review','resolved','denied'))")
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (2)')
            v = 2
        if v == 2:
            _migrate_postgres_devices(d)
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (3)')
            v = 3
        if v == 3:
            _migrate_postgres_device_credentials(d)
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (4)')
            v = 4
        if v == 4:
            d.write('ALTER TABLE people ADD COLUMN IF NOT EXISTS photo_path TEXT DEFAULT NULL')
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (5)')
            v = 5
        if v == 5:
            d.write('ALTER TABLE event_meta ADD COLUMN IF NOT EXISTS snapshot_path TEXT DEFAULT NULL')
            d.write('ALTER TABLE event_meta ADD COLUMN IF NOT EXISTS temperature DOUBLE PRECISION')
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (6)')
            v = 6
        if v == 6:
            d.write('''CREATE TABLE IF NOT EXISTS door_open_suppressions (
                           ip TEXT NOT NULL,
                           port INTEGER NOT NULL,
                           event_id TEXT NOT NULL,
                           expires_at BIGINT NOT NULL,
                           PRIMARY KEY (ip, port)
                       )''')
            d.write('CREATE INDEX IF NOT EXISTS door_open_suppressions_expiry ON door_open_suppressions(expires_at)')
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (7)')
            v = 7
        if v == 7:
            d.write('ALTER TABLE events ALTER COLUMN person_id DROP NOT NULL')
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (?)', (SCHEMA_VERSION,))
            v = SCHEMA_VERSION
        if v != SCHEMA_VERSION:
            raise RuntimeError('Unsupported database schema')
        d.write('''INSERT INTO device_details (device_id)
                   SELECT v.id FROM devices v
                   WHERE NOT EXISTS (
                       SELECT 1 FROM device_details m WHERE m.device_id=v.id
                   )''')


def _migrate_postgres_devices(d):
    d.write('DROP TABLE IF EXISTS device_checks')
    d.write('ALTER TABLE devices DROP COLUMN IF EXISTS kind')
    d.write('ALTER TABLE devices DROP COLUMN IF EXISTS state')
    for column in ('firmware', 'archived', 'check_state', 'checked_at', 'latency_ms'):
        d.write('ALTER TABLE device_details DROP COLUMN IF EXISTS ' + column)
    d.write('''ALTER TABLE device_details ADD COLUMN IF NOT EXISTS
               position INTEGER NOT NULL DEFAULT 0 CHECK(position IN (1, -1, 0))''')


def _migrate_postgres_device_credentials(d):
    d.write('ALTER TABLE device_details ADD COLUMN IF NOT EXISTS username TEXT DEFAULT NULL')
    d.write('ALTER TABLE device_details ADD COLUMN IF NOT EXISTS password TEXT DEFAULT NULL')


def ready():
    with database() as d:
        if d.one('SELECT MAX(version) AS v FROM schema_version')['v'] != SCHEMA_VERSION:
            return False
        d.one('SELECT id,label,model,note,updated_at FROM devices WHERE 1=0')
        d.one('SELECT manufacturer,serial,location,ip,port,position,username,password FROM device_details WHERE 1=0')
        d.one('SELECT photo_path FROM people WHERE 1=0')
        d.one('SELECT snapshot,snapshot_path,temperature FROM event_meta WHERE 1=0')
        d.one('SELECT ip,port,event_id,expires_at FROM door_open_suppressions WHERE 1=0')
        return True