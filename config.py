import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def load_env():
    env_file = ROOT / '.env'
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            if line.startswith('export '):
                line = line[7:].lstrip()
            key, value = line.split('=', 1)
            key = key.strip()
            if os.environ.get('MGSA_TEST_MODE') == '1' and key.startswith('HIK_'):
                continue
            value = value.strip()
            if value[:1] in ('"', "'") and value[-1:] == value[:1]:
                value = value[1:-1]
            if key:
                os.environ.setdefault(key, value)

    aliases = {
        'MGSA_DB': 'DB_NAME',
        'MGSA_DB_USER': 'DB_USER',
        'MGSA_DB_PASS': 'DB_PASSWORD',
        'MGSA_DB_HOST': 'DB_HOST',
        'MGSA_DB_PORT': 'DB_PORT',
    }
    for target, source in aliases.items():
        if target not in os.environ and source in os.environ:
            os.environ[target] = os.environ[source]
