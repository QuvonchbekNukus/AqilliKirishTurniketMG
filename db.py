import contextlib, os, sqlite3, time, uuid

from config import load_env, sqlite_path

load_env()
VERSION = '1.0.0-rc2'
SQLITE_PATH = sqlite_path()
IS_TEST = SQLITE_PATH is not None
SCHEMA_VERSION = 2

SCHEMA = '''
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','operator','viewer')), active INTEGER NOT NULL CHECK(active IN (0,1)), created_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), csrf TEXT NOT NULL, expires BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts (id TEXT PRIMARY KEY, key_hash TEXT NOT NULL, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS attempts_key_time ON login_attempts(key_hash,created_at);
CREATE TABLE IF NOT EXISTS people (id TEXT PRIMARY KEY, category TEXT NOT NULL CHECK(category IN ('military','civilian','visitor')), full_name TEXT NOT NULL, department TEXT NOT NULL, rank TEXT NOT NULL, position TEXT NOT NULL, reference TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1)), photo {blob}, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS people_category ON people(category,active,full_name);
CREATE TABLE IF NOT EXISTS permits (id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id), starts_on TEXT NOT NULL, ends_on TEXT NOT NULL, reason TEXT NOT NULL, revoked INTEGER NOT NULL CHECK(revoked IN (0,1)), created_by TEXT NOT NULL REFERENCES users(id), created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS permits_person ON permits(person_id,starts_on,ends_on);
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, person_id TEXT NOT NULL REFERENCES people(id), direction TEXT NOT NULL CHECK(direction IN ('entry','exit')), state TEXT NOT NULL CHECK(state IN ('recorded','review','resolved','denied')), note TEXT NOT NULL, created_at BIGINT NOT NULL, created_by TEXT NOT NULL REFERENCES users(id), reviewed_by TEXT REFERENCES users(id), reviewed_at BIGINT, review_note TEXT);
CREATE INDEX IF NOT EXISTS events_time ON events(created_at,id);
CREATE INDEX IF NOT EXISTS events_person ON events(person_id,created_at,id);
CREATE TABLE IF NOT EXISTS devices (id TEXT PRIMARY KEY, label TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('terminal','camera','server','other')), model TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('not_checked','checked','offline')), note TEXT NOT NULL, updated_at BIGINT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (id TEXT PRIMARY KEY, actor_id TEXT REFERENCES users(id), action TEXT NOT NULL, object_id TEXT NOT NULL, created_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS audit_time ON audit(created_at,id);
CREATE TABLE IF NOT EXISTS device_details (device_id TEXT PRIMARY KEY REFERENCES devices(id), manufacturer TEXT NOT NULL DEFAULT '', serial TEXT NOT NULL DEFAULT '', firmware TEXT NOT NULL DEFAULT '', location TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '', port INTEGER NOT NULL DEFAULT 0 CHECK(port BETWEEN 0 AND 65535), archived INTEGER NOT NULL DEFAULT 0 CHECK(archived IN (0,1)), check_state TEXT NOT NULL DEFAULT 'tcp_not_checked' CHECK(check_state IN ('tcp_not_checked','tcp_reachable','tcp_unreachable')), checked_at BIGINT, latency_ms INTEGER);
CREATE TABLE IF NOT EXISTS device_checks (id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES devices(id), actor_id TEXT NOT NULL REFERENCES users(id), ip TEXT NOT NULL, port INTEGER NOT NULL, check_state TEXT NOT NULL CHECK(check_state IN ('tcp_reachable','tcp_unreachable')), latency_ms INTEGER, checked_at BIGINT NOT NULL);
CREATE INDEX IF NOT EXISTS device_checks_time ON device_checks(device_id,checked_at,id);
CREATE TABLE IF NOT EXISTS event_meta (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    device_id TEXT REFERENCES devices(id),
    minor_code INTEGER,
    snapshot {blob}
);
CREATE INDEX IF NOT EXISTS event_meta_device ON event_meta(device_id);
'''


class DB:
    def __init__(self):
        if IS_TEST:
            self.conn = sqlite3.connect(SQLITE_PATH, timeout=10)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute('PRAGMA foreign_keys=ON')
        else:
            import psycopg2
            from psycopg2.extras import RealDictCursor
            # Windows'da socket o'rniga TCP (127.0.0.1:5432), Linux'da esa env orqali /var/run/postgresql ishlaydi
            default_host = '127.0.0.1' if os.name == 'nt' else '/var/run/postgresql'
            conn_kwargs = dict(
                dbname=os.environ.get('MGSA_DB', 'mg_smart_access'),
                user=os.environ.get('MGSA_DB_USER', 'mgsa'),
                host=os.environ.get('MGSA_DB_HOST', default_host),
                connect_timeout=5,
                cursor_factory=RealDictCursor,
                options='-c statement_timeout=15000 -c lock_timeout=5000',
            )
            if os.environ.get('MGSA_DB_PORT'):
                conn_kwargs['port'] = os.environ['MGSA_DB_PORT']
            if os.environ.get('MGSA_DB_PASS'):
                conn_kwargs['password'] = os.environ['MGSA_DB_PASS']
            self.conn = psycopg2.connect(**conn_kwargs)

    def execute(self, sql, params=()):
        c = self.conn.cursor()
        c.execute(sql if IS_TEST else sql.replace('?', '%s'), params)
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
        if table not in ('users', 'login_attempts'):
            raise ValueError('invalid lock')
        if not IS_TEST:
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


def init_db():
    with database() as d:
        for sql in SCHEMA.format(blob='BLOB' if IS_TEST else 'BYTEA').split(';'):
            if sql.strip():
                d.write(sql)
        v = d.one('SELECT MAX(version) AS v FROM schema_version')['v']
        if v is None:
            d.write('INSERT INTO schema_version VALUES (?)', (SCHEMA_VERSION,))
        elif v == 1:
            if IS_TEST:
                _migrate_sqlite_events_state(d.conn)
            else:
                d.write('ALTER TABLE events DROP CONSTRAINT IF EXISTS events_state_check')
                d.write("ALTER TABLE events ADD CONSTRAINT events_state_check CHECK(state IN ('recorded','review','resolved','denied'))")
            d.write('DELETE FROM schema_version')
            d.write('INSERT INTO schema_version VALUES (?)', (SCHEMA_VERSION,))
        elif v != SCHEMA_VERSION:
            raise RuntimeError('Unsupported database schema')
        d.write('INSERT INTO device_details (device_id) SELECT id FROM devices WHERE id NOT IN (SELECT device_id FROM device_details)')


def _migrate_sqlite_events_state(conn):
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    if not row or "'denied'" in row[0]:
        return
    import re

    create_sql = re.sub(
        r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?events\s*\(',
        'CREATE TABLE events_migration (',
        row[0],
        count=1,
        flags=re.IGNORECASE,
    )
    updated_sql, replacements = re.subn(
        r"CHECK\s*\(\s*state\s+IN\s*\(\s*'recorded'\s*,\s*'review'\s*,\s*'resolved'\s*\)\s*\)",
        "CHECK(state IN ('recorded','review','resolved','denied'))",
        create_sql,
        count=1,
        flags=re.IGNORECASE,
    )
    if replacements != 1:
        raise RuntimeError('Cannot safely migrate events.state constraint')

    conn.commit()
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(updated_sql)
        conn.execute('INSERT INTO events_migration SELECT * FROM events')
        conn.execute('DROP TABLE events')
        conn.execute('ALTER TABLE events_migration RENAME TO events')
        conn.execute('CREATE INDEX events_time ON events(created_at,id)')
        conn.execute('CREATE INDEX events_person ON events(person_id,created_at,id)')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute('PRAGMA foreign_keys=ON')
    violations = conn.execute('PRAGMA foreign_key_check').fetchall()
    if violations:
        raise RuntimeError('Foreign-key check failed after events migration')


def ready():
    with database() as d:
        if d.one('SELECT MAX(version) AS v FROM schema_version')['v'] != SCHEMA_VERSION:
            return False
        d.one('SELECT COUNT(*) AS n FROM device_details WHERE 1=0')
        d.one('SELECT COUNT(*) AS n FROM device_checks WHERE 1=0')
        d.one('SELECT COUNT(*) AS n FROM event_meta WHERE 1=0')
        return True