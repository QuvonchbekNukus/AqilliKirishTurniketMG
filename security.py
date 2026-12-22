import base64,hashlib,hmac,re,secrets
ITER=600000
USERNAME=re.compile(r'^[a-z0-9][a-z0-9_.-]{2,31}$')
def token():return secrets.token_urlsafe(32)
def digest(v):return hashlib.sha256(v.encode()).hexdigest()
def valid_password(v):return isinstance(v,str) and 14<=len(v)<=128 and len(v.encode('utf-8'))<=512
def password_hash(v):
    if not valid_password(v):raise ValueError('password policy')
    s=secrets.token_bytes(16);h=hashlib.pbkdf2_hmac('sha256',v.encode(),s,ITER)
    return f'pbkdf2_sha256${ITER}${s.hex()}${h.hex()}'
def verify(v,stored):
    if not isinstance(v,str) or len(v)>128 or len(v.encode())>512:return False
    try:
        name,n,s,h=stored.split('$');assert name=='pbkdf2_sha256' and int(n)==ITER
        calc=hashlib.pbkdf2_hmac('sha256',v.encode(),bytes.fromhex(s),ITER)
        return hmac.compare_digest(calc,bytes.fromhex(h))
    except (ValueError,AssertionError):return False
DUMMY=f'pbkdf2_sha256${ITER}${"00"*16}${"00"*32}'

# Short-lived signed pre-session dedicated to login; separate from authenticated session.
# One random browser nonce remains stable across tabs and renewals.
import os,time
from pathlib import Path
LOGIN_COOKIE='__Host-mgsa_login_v2'
LOGIN_TTL=30*60
_LOGIN_RE=re.compile(r'^([A-Za-z0-9_-]{43})\.([0-9]{1,12})\.([a-f0-9]{64})$')
def _login_key():
    raw=Path(os.environ.get('MGSA_LOGIN_SECRET_FILE','/etc/mg-smart-access/login_secret')).read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[0-9a-f]{64}',raw):raise RuntimeError('Invalid login signing key')
    return bytes.fromhex(raw)
def _login_mac(label, data):
    return hmac.new(_login_key(),(label+':'+data).encode('ascii'),hashlib.sha256).hexdigest()
def issue_login_cookie(nonce=None, timestamp=None):
    nonce=nonce or token();timestamp=int(time.time()) if timestamp is None else int(timestamp)
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}',nonce):raise ValueError('Invalid login nonce')
    data=f'{nonce}.{timestamp}'
    return data+'.'+_login_mac('login-cookie-v2',data)
def read_login_cookie(value, timestamp=None):
    m=_LOGIN_RE.fullmatch(value or '')
    if not m:return None
    nonce,issued,mac=m.groups();issued=int(issued);ts=int(time.time()) if timestamp is None else int(timestamp)
    if not 0<=ts-issued<LOGIN_TTL:return None
    data=f'{nonce}.{issued}'
    if not hmac.compare_digest(mac,_login_mac('login-cookie-v2',data)):return None
    return {'nonce':nonce,'issued':issued,'csrf':_login_mac('login-csrf-v2',nonce)}
