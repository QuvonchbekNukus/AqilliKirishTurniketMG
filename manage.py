import getpass, sys, time
from db import database, init_db, uid, ready
from security import USERNAME, password_hash, valid_password


def main():
    if sys.argv[1:] == ['init']:
        init_db()
        print('schema ready')
        return
    if sys.argv[1:] == ['check']:
        if not ready():
            raise SystemExit('schema not ready')
        print('database schema ready')
        return
    if len(sys.argv) == 4 and sys.argv[1] in ('create-admin', 'reset-password') and sys.argv[3] == '--stdin':
        name = sys.argv[2].lower()
        pw = sys.stdin.readline().rstrip('\n')
        if not USERNAME.fullmatch(name) or not valid_password(pw):
            raise SystemExit('Invalid username/password')
        hashv = password_hash(pw)
        with database() as d:
            d.lock('users')
            u = d.one('SELECT id FROM users WHERE username=?', (name,))
            if sys.argv[1] == 'create-admin':
                if u:
                    raise SystemExit('User already exists')
                rid = uid()
                d.write('INSERT INTO users VALUES (?,?,?,?,?,?)', (rid, name, hashv, 'admin', 1, int(time.time())))
                d.audit(None, 'user.bootstrap', rid)
            else:
                if not u:
                    raise SystemExit('User not found')
                d.write('UPDATE users SET password_hash=? WHERE id=?', (hashv, u['id']))
                d.write('DELETE FROM sessions WHERE user_id=?', (u['id'],))
                d.audit(None, 'user.reset', u['id'])
        print('User operation complete')
        return
    if sys.argv[1:] == ['init-fr']:
        with database() as d:
            now_ts = int(time.time())
            # 1. Fon xizmati (fr_listener.py) uchun tizim foydalanuvchisi (active=0 -> veb-panelga kira olmaydi)
            sys_user = d.one('SELECT id FROM users WHERE username=?', ('fr_system',))
            if not sys_user:
                d.write('INSERT INTO users VALUES (?,?,?,?,?,?)', (uid(), 'fr_system', password_hash('Fr-system-disabled_2026!'), 'operator', 0, now_ts))
                print('fr_system user created')
            else:
                print('fr_system user already exists')

            # 2. Bazada yo'q (noma'lum) odamlar uchun maxsus yozuv
            unk = d.one('SELECT id FROM people WHERE reference=?', ('__unknown__',))
            if not unk:
                d.write('INSERT INTO people VALUES (?,?,?,?,?,?,?,?,?,?,?)', (uid(), 'visitor', "Noma'lum tashrif buyuruvchi", '', '', '', '__unknown__', 0, None, now_ts, now_ts))
                print('__unknown__ person created')
            else:
                print('__unknown__ person already exists')
        return
    raise SystemExit('Usage: manage.py init | check | init-fr | create-admin USER --stdin | reset-password USER --stdin')


if __name__ == '__main__':
    main()